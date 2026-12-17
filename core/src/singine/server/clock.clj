(ns singine.server.clock
  "Lived time — the pure model behind the singine server main loop.

   The loop does not count ticks. Each turn it *observes* two clocks and
   asks this namespace what happened since the last observation:

     :wall  System/currentTimeMillis — what the world says the time is.
            Can jump (NTP step, manual change), can go backwards.
     :mono  System/nanoTime          — how long this process actually
            lived. Never goes backwards; on macOS and Linux it does NOT
            advance while the machine is asleep.

   Comparing the two clocks tells real life apart from scheduling:

     wall Δ ≈ mono Δ ≈ planned   normal life               → :tick
     wall Δ ≈ mono Δ ≫ planned   we were stalled (GC, load) → :late
     wall Δ ≫ mono Δ, large      machine was asleep         → :wake
     wall Δ ≫ mono Δ, small      clock stepped forward      → :clock-step
     wall Δ < 0                  clock stepped backward     → :clock-step

   Boundaries (minute, hour, day, week, month, year) are computed in the
   configured zone, so a :30-offset zone (Asia/Tehran, Asia/Kolkata) gets
   its hours at :30 UTC and DST days are 23 or 25 hours long. Each
   boundary fires ONCE per observation with :crossed n — after a 3-hour
   sleep you get one :minute event with :crossed 180, not 180 events.

   Time never runs backwards for subscribers: a backward clock step moves
   the wall clock but not the high-water mark; boundary events stay quiet
   until the wall catches up with what was already lived.

   Optional: with a :place (lat/lon) the sun is tracked too (NOAA solar
   position approximation, ~1 min accuracy) and :solar events mark dawn,
   sunrise, sunset and dusk.

   Everything here is pure: (step state observation) → {:state :events}.
   The impure driver is singine.server.loop.

   URN: urn:singine:server:clock"
  (:require [singine.pos.calendar :as cal])
  (:import [java.time Instant ZonedDateTime ZoneId DayOfWeek]
           [java.time.temporal ChronoUnit IsoFields TemporalAdjusters]))

;; ── Places ───────────────────────────────────────────────────────────────────
;; Small seed table so `--place BRU` works without a geo database.
;; Keys match the IATA codes used by /loc and /timez.

(def places
  {"BRU" {:code "BRU" :name "Brussels"  :lat 50.8503 :lon   4.3517 :zone "Europe/Brussels"}
   "LHR" {:code "LHR" :name "London"    :lat 51.5072 :lon  -0.1276 :zone "Europe/London"}
   "CDG" {:code "CDG" :name "Paris"     :lat 48.8566 :lon   2.3522 :zone "Europe/Paris"}
   "AMS" {:code "AMS" :name "Amsterdam" :lat 52.3676 :lon   4.9041 :zone "Europe/Amsterdam"}
   "IKA" {:code "IKA" :name "Tehran"    :lat 35.6892 :lon  51.3890 :zone "Asia/Tehran"}
   "NYC" {:code "NYC" :name "New York"  :lat 40.7128 :lon -74.0060 :zone "America/New_York"}
   "SFO" {:code "SFO" :name "San Francisco" :lat 37.7749 :lon -122.4194 :zone "America/Los_Angeles"}
   "NRT" {:code "NRT" :name "Tokyo"     :lat 35.6762 :lon 139.6503 :zone "Asia/Tokyo"}})

;; ── Configuration ────────────────────────────────────────────────────────────

(def default-config
  {:zone           nil     ;; ZoneId or string; nil → place zone → system default
   :place          nil     ;; {:lat :lon ...} or IATA code string; nil → no sun
   :tick-ms        1000    ;; cadence; ticks align to wall-clock multiples of this
   :late-ms        250     ;; mono overrun beyond plan that counts as :late
   :skew-ms        1000    ;; |wall Δ − mono Δ| beyond this is a clock event
   :wake-ms        30000}) ;; forward skew at least this large is a :wake, not a step

(defn resolve-config
  "Normalise a user config: resolve :place codes and :zone strings."
  [cfg]
  (let [cfg   (merge default-config cfg)
        place (let [p (:place cfg)]
                (cond
                  (string? p) (or (get places (.toUpperCase ^String p))
                                  (throw (ex-info (str "unknown place: " p
                                                       " (known: " (apply str (interpose ", " (sort (keys places)))) ")")
                                                  {:place p})))
                  (map? p)    p
                  :else       nil))
        zone  (let [z (or (:zone cfg) (:zone place))]
                (cond
                  (instance? ZoneId z) z
                  (string? z)          (ZoneId/of z)
                  :else                (ZoneId/systemDefault)))]
    (assoc cfg :place place :zone zone)))

;; ── Sun ──────────────────────────────────────────────────────────────────────
;; NOAA General Solar Position (Spencer 1971 series). Good to ~1 arc-minute
;; of declination, which is ~1 minute of sunrise time at mid latitudes.

(defn solar-position
  "Sun elevation (degrees above horizon) and hour angle for an instant at lat/lon.
   Hour angle < 0 means before solar noon (sun rising)."
  [^Instant instant lat lon]
  (let [utc   (.atZone instant (ZoneId/of "UTC"))
        doy   (.getDayOfYear utc)
        hours (+ (.getHour utc) (/ (.getMinute utc) 60.0) (/ (.getSecond utc) 3600.0))
        days  (if (.isLeapYear (.toLocalDate utc)) 366.0 365.0)
        g     (* (/ (* 2 Math/PI) days) (+ (dec doy) (/ (- hours 12) 24.0)))
        eqt   (* 229.18 (+ 0.000075
                           (* 0.001868 (Math/cos g))
                           (* -0.032077 (Math/sin g))
                           (* -0.014615 (Math/cos (* 2 g)))
                           (* -0.040849 (Math/sin (* 2 g)))))
        decl  (+ 0.006918
                 (* -0.399912 (Math/cos g))
                 (* 0.070257 (Math/sin g))
                 (* -0.006758 (Math/cos (* 2 g)))
                 (* 0.000907 (Math/sin (* 2 g)))
                 (* -0.002697 (Math/cos (* 3 g)))
                 (* 0.00148 (Math/sin (* 3 g))))
        tst   (+ (* hours 60.0) eqt (* 4.0 lon))          ;; true solar time, minutes
        ha    (- (/ tst 4.0) 180.0)                       ;; hour angle, degrees
        ha    (cond (< ha -180) (+ ha 360) (> ha 180) (- ha 360) :else ha)
        latr  (Math/toRadians lat)
        cosz  (+ (* (Math/sin latr) (Math/sin decl))
                 (* (Math/cos latr) (Math/cos decl) (Math/cos (Math/toRadians ha))))
        zen   (Math/toDegrees (Math/acos (max -1.0 (min 1.0 cosz))))]
    {:elevation (- 90.0 zen)
     :hour-angle ha
     :rising?   (neg? ha)}))

(defn solar-phase
  "Name the part of the day from sun elevation (standard twilight bands).
   -0.833° accounts for refraction + solar radius (the visible sunrise)."
  [elevation]
  (cond
    (> elevation -0.833) :day
    (> elevation -6)     :civil-twilight
    (> elevation -12)    :nautical-twilight
    (> elevation -18)    :astronomical-twilight
    :else                :night))

(defn- solar-transition
  "Name what a person would call a phase change, or nil."
  [from to rising?]
  (cond
    (and (= to :day) (not= from :day))                       :sunrise
    (and (= from :day) (not= to :day))                       :sunset
    (and rising? (= to :civil-twilight) (not= from :day))    :dawn
    (and (not rising?) (= from :civil-twilight)
         (not= to :day))                                     :dusk
    :else                                                    nil))

;; ── Moment: one instant, seen the way a person would see it ─────────────────

(defn moment
  "Describe wall-clock millis as a lived moment in cfg's zone."
  [cfg wall-ms]
  (let [^ZoneId zone (:zone cfg)
        inst  (Instant/ofEpochMilli wall-ms)
        zdt   (ZonedDateTime/ofInstant inst zone)
        place (:place cfg)
        sun   (when place
                (let [p (solar-position inst (:lat place) (:lon place))]
                  (assoc p :phase (solar-phase (:elevation p)))))]
    (cond-> {:wall-ms   wall-ms
             :instant   inst
             :zoned     zdt
             :iso       (str (.toOffsetDateTime zdt))
             :zone      (str zone)
             :offset-s  (.getTotalSeconds (.getOffset zdt))
             :date      (.toLocalDate zdt)
             :weekday   (keyword (.toLowerCase (str (.getDayOfWeek zdt))))
             :iso-week  (.get zdt IsoFields/WEEK_OF_WEEK_BASED_YEAR)
             :hour      (.getHour zdt)
             :minute    (.getMinute zdt)}
      sun (assoc :sun sun))))

;; ── Boundaries ───────────────────────────────────────────────────────────────

(defn- crossings
  "How many local boundaries of each unit lie in (a, b]. Zone-aware."
  [a b]
  (let [^ZonedDateTime za (:zoned a)
        ^ZonedDateTime zb (:zoned b)
        da   (:date a) db (:date b)
        mon  (fn [d] (.with d (TemporalAdjusters/previousOrSame DayOfWeek/MONDAY)))]
    {:minute (.between ChronoUnit/MINUTES (.truncatedTo za ChronoUnit/MINUTES) (.truncatedTo zb ChronoUnit/MINUTES))
     :hour   (.between ChronoUnit/HOURS   (.truncatedTo za ChronoUnit/HOURS)   (.truncatedTo zb ChronoUnit/HOURS))
     :day    (.between ChronoUnit/DAYS   da db)
     :week   (.between ChronoUnit/WEEKS  (mon da) (mon db))
     :month  (.between ChronoUnit/MONTHS (.withDayOfMonth da 1) (.withDayOfMonth db 1))
     :year   (- (.getYear db) (.getYear da))}))

(def boundary-units [:minute :hour :day :week :month :year])

(defn- boundary-events [prev now catch-up?]
  (let [n (crossings prev now)]
    (for [u boundary-units
          :let [k (get n u)]
          :when (pos? k)]
      (cond-> {:type :boundary :unit u :crossed k :at (:iso now)}
        catch-up? (assoc :catch-up true)
        (= u :day) (assoc :date (str (:date now))
                          :weekday (:weekday now)
                          :calendars (cal/triple-calendar (:date now)))))))

;; ── Step ─────────────────────────────────────────────────────────────────────

(defn init
  "Initial state from a first observation {:wall ms :mono ns}."
  [cfg {:keys [wall mono]}]
  (let [cfg (resolve-config cfg)
        m   (moment cfg wall)]
    {:cfg     cfg
     :seq     0
     :born    m
     :obs     {:wall wall :mono mono}
     :now     m          ;; what the wall clock says
     :lived   m          ;; high-water mark: never moves backwards
     :awake-ns 0         ;; mono time actually lived
     :slept-ms 0}))      ;; wall time spent asleep

(defn- classify
  "Compare the two clocks across one interval."
  [cfg {:keys [wall-d mono-d planned-ms]}]
  (let [mono-ms (/ mono-d 1e6)
        skew    (- wall-d mono-ms)]
    (cond
      (< wall-d 0)
      {:type :clock-step :direction :backward :by-ms (- (long skew))}

      (>= skew (:wake-ms cfg))
      {:type :wake :slept-ms (long skew)}

      (> (Math/abs skew) (:skew-ms cfg))
      {:type :clock-step :direction (if (pos? skew) :forward :backward)
       :by-ms (Math/abs (long skew))}

      (and planned-ms (> (- mono-ms planned-ms) (:late-ms cfg)))
      {:type :late :late-ms (long (- mono-ms planned-ms))}

      :else nil)))

(defn step
  "Advance lived time by one observation.

   obs: {:wall ms :mono ns :planned-ms ms-the-driver-meant-to-wait (optional)}
   →    {:state state' :events [...]}

   Events, in order: clock anomalies, :offset, boundaries, :solar, :tick."
  [state {:keys [wall mono planned-ms]}]
  (let [cfg     (:cfg state)
        prev    (:now state)
        lived   (:lived state)
        wall-d  (- wall (get-in state [:obs :wall]))
        mono-d  (- mono (get-in state [:obs :mono]))
        anomaly (classify cfg {:wall-d wall-d :mono-d mono-d :planned-ms planned-ms})
        now     (moment cfg wall)
        ahead?  (> wall (:wall-ms lived))
        lived'  (if ahead? now lived)
        catch?  (contains? #{:wake :clock-step} (:type anomaly))
        events  (concat
                  (when anomaly
                    [(assoc anomaly :at (:iso now) :from (:iso prev))])
                  (when (and ahead? (not= (:offset-s lived) (:offset-s now)))
                    [{:type :offset :zone (:zone now)
                      :from-s (:offset-s lived) :to-s (:offset-s now) :at (:iso now)}])
                  (when ahead?
                    (boundary-events lived now catch?))
                  (when (and ahead? (:sun now) (:sun lived)
                             (not= (get-in lived [:sun :phase]) (get-in now [:sun :phase])))
                    (let [from (get-in lived [:sun :phase])
                          to   (get-in now [:sun :phase])]
                      [(cond-> {:type :solar :from from :to to
                                :elevation (get-in now [:sun :elevation]) :at (:iso now)}
                         (solar-transition from to (get-in now [:sun :rising?]))
                         (assoc :name (solar-transition from to (get-in now [:sun :rising?])))
                         catch? (assoc :catch-up true))]))
                  [{:type :tick :at (:iso now) :seq (inc (:seq state))}])]
    {:state  (-> state
                 (assoc :obs {:wall wall :mono mono} :now now :lived lived')
                 (update :seq inc)
                 (update :awake-ns + mono-d)
                 (update :slept-ms + (if (= :wake (:type anomaly)) (:slept-ms anomaly) 0)))
     :events (vec events)}))

;; ── Scheduling ───────────────────────────────────────────────────────────────

(defn ms-until-next-tick
  "Milliseconds from wall-ms to the next wall-clock multiple of tick-ms.
   Aligns to the real second/minute grid rather than accumulating drift."
  [wall-ms tick-ms]
  (let [r (- tick-ms (mod wall-ms tick-ms))]
    (if (zero? r) tick-ms r)))

;; ── View ─────────────────────────────────────────────────────────────────────

(defn summary
  "JSON-friendly snapshot of lived time (for /clock and logs)."
  [state]
  (let [{:keys [now lived born cfg]} state]
    (cond-> {:now        (:iso now)
             :lived      (:iso lived)
             :zone       (:zone now)
             :weekday    (name (:weekday now))
             :iso-week   (:iso-week now)
             :born       (:iso born)
             :seq        (:seq state)
             :awake-s    (quot (:awake-ns state) 1000000000)
             :slept-s    (quot (:slept-ms state) 1000)
             :behind-ms  (max 0 (- (:wall-ms lived) (:wall-ms now)))
             :calendars  (let [c (cal/triple-calendar (:date now))]
                           {:gregorian (get-in c [:gregorian :iso])
                            :persian   (select-keys (:persian c) [:year :month :day])
                            :chinese   (select-keys (:chinese c) [:sexagenary :animal])})}
      (:place cfg) (assoc :place (select-keys (:place cfg) [:code :name :lat :lon])
                          :sun   (let [s (:sun now)]
                                   {:phase     (name (:phase s))
                                    :elevation (/ (Math/round (* 10 (:elevation s))) 10.0)
                                    :rising    (:rising? s)})))))
