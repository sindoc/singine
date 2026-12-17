(ns singine.server.clock-test
  "tc-clock01..tc-clock10 — lived time: pure clock model + loop driver,
   exercised with a fake world (wall + mono clocks under test control)."
  (:require [clojure.test :refer [deftest is testing]]
            [singine.server.clock :as clock]
            [singine.server.loop :as life])
  (:import [java.time Instant]))

(defn- ms [iso] (.toEpochMilli (Instant/parse iso)))
(def ^:private s 1000000000)  ;; one second of mono time, ns

(defn- run-obs
  "Feed observations [[wall-iso mono-ns planned-ms?] ...] through step.
   Returns {:state :events (per step)}."
  [cfg [[w0 m0] & more]]
  (reduce (fn [{:keys [state] :as acc} [w m planned]]
            (let [r (clock/step state {:wall (ms w) :mono m :planned-ms planned})]
              (-> acc (assoc :state (:state r)) (update :events conj (:events r)))))
          {:state (clock/init cfg {:wall (ms w0) :mono m0}) :events []}
          more))

(defn- of-type [t evs] (filter #(= t (:type %)) evs))
(defn- unit [u evs] (first (filter #(and (= :boundary (:type %)) (= u (:unit %))) evs)))

(deftest tc-clock01-quiet-second
  (let [{[evs] :events} (run-obs {:zone "UTC"} [["2026-12-03T10:00:00Z" 0]
                                                ["2026-12-03T10:00:01Z" s 1000]])]
    (is (= [:tick] (map :type evs)))))

(deftest tc-clock02-minute-boundary
  (let [{[evs] :events} (run-obs {:zone "UTC"} [["2026-12-03T10:00:59Z" 0]
                                                ["2026-12-03T10:01:00Z" s 1000]])]
    (is (= 1 (:crossed (unit :minute evs))))
    (is (nil? (unit :hour evs)))))

(deftest tc-clock03-laptop-sleeps-across-midnight
  ;; wall jumps 3h, mono advances 1s: the machine was asleep
  (let [{[evs] :events st :state}
        (run-obs {:zone "UTC"} [["2026-12-03T22:30:00Z" 0]
                                ["2026-12-04T01:30:00Z" s 1000]])]
    (is (= :wake (:type (first evs))))
    (is (= (* 3 3600 1000) (+ 1000 (:slept-ms (first evs)))))
    (is (= 180 (:crossed (unit :minute evs))) "one coalesced event, not 180")
    (is (= 3 (:crossed (unit :hour evs))))
    (is (:catch-up (unit :day evs)))
    (is (= "2026-12-04" (:date (unit :day evs))))
    (is (contains? (:calendars (unit :day evs)) :persian))
    (is (= 10799 (quot (:slept-ms st) 1000)))))

(deftest tc-clock04-time-does-not-run-backwards
  ;; NTP steps the wall clock back 2 minutes over a minute boundary
  (let [{[back quiet resume] :events st :state}
        (run-obs {:zone "UTC"} [["2026-12-03T10:02:00Z" 0]
                                ["2026-12-03T10:00:01Z" s 1000]       ;; stepped back
                                ["2026-12-03T10:01:01Z" (* 61 s) 1000] ;; not yet caught up
                                ["2026-12-03T10:02:01Z" (* 121 s) 1000]])]
    (is (= {:type :clock-step :direction :backward}
           (select-keys (first back) [:type :direction])))
    (is (empty? (of-type :boundary back)))
    (is (empty? (of-type :boundary quiet)) "10:01 was already lived")
    (is (empty? (of-type :boundary resume)) "10:02 too")
    (is (= "2026-12-03T10:02:01Z" (:lived (clock/summary st))))))

(deftest tc-clock05-dst-spring-forward-brussels
  ;; 2026-03-29 01:00Z: 02:00 CET → 03:00 CEST
  (let [{[evs] :events} (run-obs {:zone "Europe/Brussels"}
                                 [["2026-03-29T00:59:59Z" 0]
                                  ["2026-03-29T01:00:00Z" s 1000]])]
    (is (= {:from-s 3600 :to-s 7200} (select-keys (first (of-type :offset evs)) [:from-s :to-s])))
    (is (= 1 (:crossed (unit :hour evs))) "01:59:59 → 03:00:00 local is one real hour")))

(deftest tc-clock06-half-hour-zone
  ;; Tehran is UTC+3:30: the local hour turns at :30 UTC
  (let [{[a b] :events} (run-obs {:zone "Asia/Tehran"}
                                 [["2026-12-03T09:59:59Z" 0]
                                  ["2026-12-03T10:00:00Z" s 1000]
                                  ["2026-12-03T10:30:00Z" (* 1801 s) 1800000]])]
    (is (nil? (unit :hour a)))
    (is (= 1 (:crossed (unit :hour b))))))

(deftest tc-clock07-sun-over-brussels
  (let [cfg (clock/resolve-config {:place "BRU"})
        at  #(get-in (clock/moment cfg (ms %)) [:sun :phase])]
    (is (= "Europe/Brussels" (str (:zone cfg))))
    (is (= :day   (at "2026-06-21T12:00:00Z")))
    (is (= :night (at "2026-12-21T23:00:00Z")))
    ;; Brussels 2026-12-03: sunrise 08:25 local (07:25Z), sunset 16:41 (15:41Z)
    (let [{[rise set] :events} (run-obs {:place "BRU"}
                                        [["2026-12-03T07:20:00Z" 0]
                                         ["2026-12-03T07:30:00Z" (* 600 s) 600000]
                                         ["2026-12-03T15:45:00Z" (* 600 s) 600000]])]
      (is (= :sunrise (:name (first (of-type :solar rise)))))
      (is (= :sunset  (:name (first (of-type :solar set))))))))

(deftest tc-clock08-late-and-step
  (let [{[late step] :events}
        (run-obs {:zone "UTC"} [["2026-12-03T10:00:00Z" 0]
                                ["2026-12-03T10:00:03Z" (* 3 s) 1000]  ;; GC stall
                                ["2026-12-03T10:00:09Z" (* 4 s) 1000]])] ;; NTP +5s
    (is (= 2000 (:late-ms (first late))))
    (is (= {:type :clock-step :direction :forward :by-ms 5000}
           (select-keys (first step) [:type :direction :by-ms])))))

(deftest tc-clock09-aligned-scheduling
  (is (= 1000 (clock/ms-until-next-tick (ms "2026-12-03T10:00:00.000Z") 1000)))
  (is (= 1    (clock/ms-until-next-tick (ms "2026-12-03T10:00:00.999Z") 1000)))
  (is (= 750  (clock/ms-until-next-tick (ms "2026-12-03T10:00:00.250Z") 1000))))

(deftest tc-clock10-loop-turn-publishes-to-subscribers
  (let [world (atom {:wall (ms "2026-12-03T10:00:59Z") :mono 0})
        lp    (life/make {:zone "UTC"} {:clocks {:observe #(deref world)}})
        seen  (promise)
        got   (atom [])]
    (life/subscribe! lp :t (fn [e] (swap! got conj (:type e))
                             (when (= :tick (:type e)) (deliver seen true))))
    (life/subscribe! lp :boom (fn [_] (throw (ex-info "subscriber bug" {}))))
    (reset! world {:wall (ms "2026-12-03T10:01:00Z") :mono s})
    (life/turn! lp 1000)
    (is (deref seen 2000 false))
    (is (= [:boundary :tick] @got) "a failing subscriber does not starve others")
    (is (= "2026-12-03T10:01Z" (:now (life/snapshot lp))))))
