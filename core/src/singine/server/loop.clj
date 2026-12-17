(ns singine.server.loop
  "The singine server main loop — the impure driver for singine.server.clock.

   Each turn:
     1. observe  — read wall + monotonic clocks
     2. step     — pure: what happened since last turn (clock/step)
     3. publish  — hand events to subscribers on a dispatch thread,
                   so a slow subscriber never delays the clock
     4. wait     — until the next real wall-clock boundary (e.g. :00.000
                   of the next second), interruptibly

   The loop owns the main thread: (run! loop) blocks until (stop! loop),
   which the JVM shutdown hook calls. Stopping finishes the current turn,
   drains queued events, then returns.

   Subscribers are plain fns of one event map. Register before or after
   run!; they are called in event order, one at a time.

     (def l (make {:place \"BRU\"}))
     (subscribe! l :printer (fn [e] (when (= :boundary (:type e)) (prn e))))
     (run! l)          ;; blocks

   URN: urn:singine:server:loop"
  (:refer-clojure :exclude [run!])
  (:require [singine.server.clock :as clock]
            [clojure.tools.logging :as log])
  (:import [java.util.concurrent CountDownLatch Executors ExecutorService
            ThreadFactory TimeUnit]))

;; ── Real clocks ──────────────────────────────────────────────────────────────

(defn system-clocks
  "The real world. Swap for a fake in tests."
  []
  {:observe (fn [] {:wall (System/currentTimeMillis) :mono (System/nanoTime)})})

;; ── Construction ─────────────────────────────────────────────────────────────

(defn- dispatch-executor ^ExecutorService []
  (Executors/newSingleThreadExecutor
    (reify ThreadFactory
      (newThread [_ r]
        (doto (Thread. ^Runnable r "singine-loop-dispatch")
          (.setDaemon true))))))

(defn make
  "Build a loop (not yet running).
   cfg: see singine.server.clock/default-config.
   opts: {:clocks (system-clocks)}"
  ([cfg] (make cfg {}))
  ([cfg {:keys [clocks] :or {clocks (system-clocks)}}]
   (let [observe (:observe clocks)]
     {:observe     observe
      :state       (atom (clock/init cfg (observe)))
      :subscribers (atom (sorted-map))
      :running     (atom false)
      :stop-latch  (CountDownLatch. 1)
      :done-latch  (CountDownLatch. 1)
      :executor    (dispatch-executor)})))

(defn subscribe!
  "Register (fn [event]) under key k. Re-registering k replaces it."
  [lp k f]
  (swap! (:subscribers lp) assoc k f)
  lp)

(defn unsubscribe! [lp k]
  (swap! (:subscribers lp) dissoc k)
  lp)

(defn snapshot
  "JSON-friendly view of lived time right now (for /clock)."
  [lp]
  (clock/summary @(:state lp)))

;; ── Publishing ───────────────────────────────────────────────────────────────

(defn- deliver! [lp events]
  (let [subs @(:subscribers lp)]
    (doseq [e events
            [k f] subs]
      (try
        (f e)
        (catch Throwable t
          (log/error t "singine-loop: subscriber" k "failed on" (:type e)))))))

(defn- publish! [lp events]
  (when (seq events)
    (.execute ^ExecutorService (:executor lp)
              ^Runnable (fn [] (deliver! lp events)))))

;; ── One turn (exposed for tests) ─────────────────────────────────────────────

(defn turn!
  "Observe once, advance state, publish events. Returns the events.
   planned-ms: how long the driver intended to wait before this turn."
  [lp planned-ms]
  (let [obs     (assoc ((:observe lp)) :planned-ms planned-ms)
        {:keys [state events]} (clock/step @(:state lp) obs)]
    (reset! (:state lp) state)
    (publish! lp events)
    events))

;; ── Run / stop ───────────────────────────────────────────────────────────────

(defn run!
  "Run the loop on the calling thread until stop! is called. Returns the
   final summary. Waits are aligned to the wall-clock tick grid and are
   interrupted immediately by stop!."
  [lp]
  (when-not (compare-and-set! (:running lp) false true)
    (throw (ex-info "singine-loop: already running" {})))
  ;; Re-anchor: time spent between make and run! (Camel startup) is not
  ;; a stall. Boundaries crossed meanwhile still fire, from :lived.
  (swap! (:state lp) assoc :obs ((:observe lp)))
  (let [tick-ms (get-in @(:state lp) [:cfg :tick-ms])
        ^CountDownLatch stop (:stop-latch lp)]
    (log/info "singine-loop: alive at" (get-in @(:state lp) [:now :iso])
              "zone" (get-in @(:state lp) [:now :zone]))
    (publish! lp [{:type :born :at (get-in @(:state lp) [:now :iso])}])
    (try
      (loop []
        (let [wall    (:wall ((:observe lp)))
              ;; +1 ms lands us just past the boundary, never just before it
              wait-ms (inc (clock/ms-until-next-tick wall tick-ms))
              stopped (.await stop wait-ms TimeUnit/MILLISECONDS)]
          (when-not stopped
            (try
              (turn! lp wait-ms)
              (catch Throwable t
                ;; a broken turn must not kill time; log and carry on
                (log/error t "singine-loop: turn failed")))
            (recur))))
      (finally
        (let [summary (clock/summary @(:state lp))
              ^ExecutorService ex (:executor lp)]
          (deliver! lp [{:type :stopping :at (:now summary)}])
          (.shutdown ex)
          (.awaitTermination ex 5 TimeUnit/SECONDS)
          (log/info "singine-loop: stopped after" (:awake-s summary) "s awake,"
                    (:slept-s summary) "s asleep")
          (reset! (:running lp) false)
          (.countDown ^CountDownLatch (:done-latch lp)))))
    (clock/summary @(:state lp))))

(defn stop!
  "Ask the loop to stop and wait (up to timeout-ms) for it to finish."
  ([lp] (stop! lp 10000))
  ([lp timeout-ms]
   (.countDown ^CountDownLatch (:stop-latch lp))
   (when @(:running lp)
     (.await ^CountDownLatch (:done-latch lp) timeout-ms TimeUnit/MILLISECONDS))))

;; ── Standard subscriber: narrate life in the log ────────────────────────────

(defn log-subscriber
  "Logs everything except per-second ticks and minute boundaries."
  [e]
  (case (:type e)
    :tick     nil
    :late     (log/warn "singine-loop: late by" (:late-ms e) "ms")
    :wake     (log/info "singine-loop: woke after" (quot (:slept-ms e) 1000) "s asleep at" (:at e))
    :clock-step (log/warn "singine-loop: wall clock stepped" (name (:direction e)) "by" (:by-ms e) "ms")
    :offset   (log/info "singine-loop: UTC offset" (:from-s e) "→" (:to-s e) "s in" (:zone e))
    :boundary (when-not (= :minute (:unit e))
                (log/info "singine-loop: new" (name (:unit e))
                          (cond-> (str "at " (:at e))
                            (> (:crossed e) 1) (str " (" (:crossed e) " crossed)")
                            (:catch-up e)      (str " [catch-up]"))))
    :solar    (log/info "singine-loop: sun" (name (:from e)) "→" (name (:to e))
                        (if (:name e) (str "(" (name (:name e)) ")") ""))
    (log/info "singine-loop:" (:type e) (:at e))))
