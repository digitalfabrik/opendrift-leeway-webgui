/*
 * User interface of the search pattern view.
 *
 * The patterns are calculated by the API (see leeway/search_pattern.py). This script only
 * sends the form values to the API and shows the response in the tables and on the map.
 * The exception is the outline of the search area: it follows the time slider, so it is
 * calculated here from the simulated positions, in the same way as the API does.
 */
(function () {
  "use strict";

  // Wait for a pause in typing before the patterns are requested
  const INPUT_DELAY = 400;
  // The time slider moves in steps of one minute
  const TIMELINE_STEP = 60000;
  // Playing the time slider shows one hour of the search per second
  const PLAYBACK_STEPS_PER_SECOND = 3600000 / TIMELINE_STEP;

  const TRACK_STYLE = { color: "#7f8c8d", weight: 1, opacity: 0.5, interactive: false };
  const AREA_STYLE = { color: "#c0392b", weight: 1, fillOpacity: 0.05, interactive: false };
  const STRANDED_STYLE = { radius: 3, color: "#34495e", weight: 1.5, fill: false, interactive: false };
  const AFLOAT_STYLE = { radius: 2.5, color: "#c0392b", weight: 0, fillOpacity: 0.8, interactive: false };
  const EXPECTED_STYLE = { radius: 8, color: "#1a2e4a", weight: 2, fillColor: "#e67e22", fillOpacity: 1 };

  const MS_PER_HOUR = 3600000;
  const NM_PER_DEGREE = 60;
  // Number of corners of the outline of the search area
  const AREA_OUTLINE_POINTS = 72;

  function formatDuration(hours) {
    const minutes = Math.round(hours * 60);
    return Math.floor(minutes / 60) + " h " + String(minutes % 60).padStart(2, "0") + " min";
  }

  /* The API returns UTC timestamps like 2022-12-05T03:00:00Z */
  function formatUtc(timestamp) {
    return timestamp.slice(0, 16).replace("T", " ") + " UTC";
  }

  function formatAngle(value, positive, negative) {
    // Round to hundredths of a minute first, so that 59.999' becomes the next degree instead of 60.00'
    const hundredths = Math.round(Math.abs(value) * 6000);
    const degrees = Math.floor(hundredths / 6000);
    const minutes = ((hundredths % 6000) / 100).toFixed(2);
    return degrees + "° " + minutes.padStart(5, "0") + "' " + (value >= 0 ? positive : negative);
  }

  function inputTimeValue(ms) {
    return new Date(ms).toISOString().slice(0, 16);
  }

  /* The message of an error response of the API */
  function errorMessage(body) {
    if (body && typeof body.detail === "string") return body.detail;
    const messages = Object.values(body || {}).flat();
    return typeof messages[0] === "string" ? messages[0] : "The search patterns could not be calculated.";
  }

  function initialise(container) {
    const L = window.L;
    const element = (id) => document.getElementById(id);
    const inputs = {
      latitude: element("sp-latitude"),
      longitude: element("sp-longitude"),
      time: element("sp-time"),
      speed: element("sp-speed"),
      spacing: element("sp-spacing"),
      sweepWidth: element("sp-sweep-width"),
      containment: element("sp-containment"),
      background: element("sp-background"),
    };
    const status = element("sp-status");
    const warning = element("sp-warning");
    const summary = element("sp-summary");
    const waypointTable = element("sp-waypoints");
    const legend = element("sp-legend");
    const exportButtons = [element("sp-gpx"), element("sp-gpx-opencpn")];
    const timeline = element("sp-timeline");
    const timelineTime = element("sp-timeline-time");
    const playButton = element("sp-timeline-play");

    // The response of the API shown at the moment and the query it was requested with
    let plans = null;
    let query = null;
    // The pattern shown on the map, chosen by clicking a row of the pattern table
    let selectedId = "parallel-sweep";
    // The map is zoomed once to the simulation and once more to the first plan
    let fittedSimulation = false;
    let fittedPlan = false;
    let inputTimer = null;
    // The period of the time slider (milliseconds since the epoch): from the vessel position to the end of the search
    let timelineStart = 0;
    let timelineEnd = 0;
    // The running playback of the time slider: the animation frame request, and the slider value and clock it started at
    let playbackFrame = null;
    let playbackStartValue = 0;
    let playbackStartClock = 0;
    // The simulated positions at all time steps, loaded once from the API (see loadDrift)
    let drift = null;
    // The time (milliseconds since the epoch, null for the end of the simulation) and the legend of the positions shown
    let particleView = null;
    // The running request of each kind, to cancel it when it is superseded
    const controllers = {};

    const map = L.map("sp-map", { preferCanvas: true, zoomSnap: 0.25 });
    map.setView([0, 0], 2);
    const graticuleLayer = L.layerGroup().addTo(map);
    const trackLayer = L.geoJSON(null, { style: TRACK_STYLE }).addTo(map);
    // The search area at the time chosen with the time slider
    const areaLayer = L.featureGroup().addTo(map);
    const planLayer = L.featureGroup().addTo(map);
    const particleLayer = L.featureGroup().addTo(map);
    // The expected position of the vessel at the time chosen with the time slider
    const expectedLayer = L.featureGroup().addTo(map);
    // The background map is only requested from the network when the user enables it
    let backgroundLayer = null;

    function setMessage(target, text) {
      target.textContent = text;
      target.hidden = text === "";
    }

    /* Request JSON from the API. A newer request of the same kind cancels the running one. */
    function request(kind, path, parameters) {
      if (controllers[kind]) controllers[kind].abort();
      const controller = new AbortController();
      controllers[kind] = controller;
      const url = container.dataset.apiUrl + path + "?" + new URLSearchParams(parameters);
      return fetch(url, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      }).then(
        (response) =>
          response
            .json()
            .catch(() => null)
            .then((body) => {
              if (!response.ok) throw new Error(errorMessage(body));
              return body;
            }),
        (error) => {
          if (error.name === "AbortError") throw error;
          throw new Error("The server could not be reached. Check the connection and try again.");
        },
      );
    }

    /* Latitude/longitude grid, as there is no background map by default */
    function drawGraticule() {
      graticuleLayer.clearLayers();
      const bounds = map.getBounds();
      const span = Math.max(bounds.getNorth() - bounds.getSouth(), 1e-6);
      const steps = [1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200].map((minutes) => minutes / 60);
      const step = steps.find((candidate) => span / candidate <= 6) || 30;
      const style = { color: "#9fb3c8", weight: 1, interactive: false };
      const label = (text, position, className) =>
        (L.marker(position, {
          interactive: false,
          icon: L.divIcon({ className: "sp-graticule-label " + className, html: "", iconSize: null }),
        })
          .addTo(graticuleLayer)
          .getElement().textContent = text);
      for (let lat = Math.ceil(bounds.getSouth() / step) * step; lat <= bounds.getNorth(); lat += step) {
        if (Math.abs(lat) > 85) continue;
        L.polyline(
          [
            [lat, bounds.getWest()],
            [lat, bounds.getEast()],
          ],
          style,
        ).addTo(graticuleLayer);
        label(formatAngle(lat, "N", "S"), [lat, bounds.getWest()], "sp-graticule-lat");
      }
      for (let lon = Math.ceil(bounds.getWest() / step) * step; lon <= bounds.getEast(); lon += step) {
        L.polyline(
          [
            [Math.max(bounds.getSouth(), -85), lon],
            [Math.min(bounds.getNorth(), 85), lon],
          ],
          style,
        ).addTo(graticuleLayer);
        label(formatAngle(lon, "E", "W"), [bounds.getSouth(), lon], "sp-graticule-lon");
      }
    }
    map.on("moveend", drawGraticule);

    function readInputs() {
      const number = (input) => (input.value.trim() === "" ? NaN : Number(input.value));
      const value = inputs.time.value;
      return {
        latitude: number(inputs.latitude),
        longitude: number(inputs.longitude),
        time: Date.parse(value.length === 16 ? value + ":00Z" : value + "Z"),
        speed: number(inputs.speed),
        spacing: number(inputs.spacing),
        sweepWidth: number(inputs.sweepWidth),
        containment: number(inputs.containment),
      };
    }

    /* Catch incomplete input before asking the API, which validates the values as well */
    function validate(values) {
      if (Number.isNaN(values.latitude) || Number.isNaN(values.longitude)) {
        return "Enter the vessel position or click on the map to set it.";
      }
      if (Math.abs(values.latitude) > 90 || Math.abs(values.longitude) > 180) return "The vessel position is invalid.";
      if (Number.isNaN(values.time)) return "Enter the time of the vessel position.";
      if (!(values.speed > 0)) return "Enter a vessel speed above 0 knots.";
      if (!(values.spacing > 0)) return "Enter a track spacing above 0 nautical miles.";
      if (!(values.sweepWidth > 0)) return "Enter a sweep width above 0 nautical miles.";
      if (!(values.containment >= 1 && values.containment <= 99)) return "The search area must be between 1 and 99 %.";
      return "";
    }

    function fitAll() {
      const bounds = L.latLngBounds([]);
      [trackLayer, areaLayer, planLayer, particleLayer].forEach((layer) => {
        if (layer.getLayers().length > 0) bounds.extend(layer.getBounds());
      });
      if (bounds.isValid()) map.fitBounds(bounds.pad(0.1));
    }

    /*
     * The simulated positions at a time in milliseconds since the epoch (the end of the simulation if null),
     * interpolated between the time steps of the simulation like the API does. Times outside of the simulation
     * are limited to it.
     */
    function particlesAt(time) {
      const times = drift.times;
      const last = times.length - 1;
      const limited = time === null ? times[last] : Math.min(Math.max(time, times[0]), times[last]);
      let low = 0;
      while (low < last - 1 && times[low + 1] <= limited) low++;
      const fraction = last === 0 ? 0 : (limited - times[low]) / (times[low + 1] - times[low]);
      const high = Math.min(low + 1, last);
      const result = { time: new Date(limited).toISOString(), afloat: [], stranded: [] };
      for (const particle of drift.particles) {
        const from = particle.positions[low];
        const to = particle.positions[high];
        (limited < particle.afloatUntil ? result.afloat : result.stranded).push([
          from[1] + (to[1] - from[1]) * fraction,
          from[0] + (to[0] - from[0]) * fraction,
        ]);
      }
      return result;
    }

    /*
     * The outline of the search area around positions (latitude, longitude) of simulated objects afloat, like
     * cloud_stats and area_outline of the API: an ellipse along the principal axes of the positions, which contains
     * the given share (between 0 and 1) of a normal distribution fitted to them. Null without positions.
     */
    function areaOutline(positions, containment) {
      if (positions.length === 0) return null;
      const sigmas = Math.sqrt(-2 * Math.log(1 - containment));
      let meanX = 0;
      let meanY = 0;
      const points = positions.map((position) => [position[1] * drift.kx, position[0] * NM_PER_DEGREE]);
      for (const point of points) {
        meanX += point[0] / points.length;
        meanY += point[1] / points.length;
      }
      let sxx = 0;
      let syy = 0;
      let sxy = 0;
      for (const point of points) {
        sxx += (point[0] - meanX) ** 2 / points.length;
        syy += (point[1] - meanY) ** 2 / points.length;
        sxy += ((point[0] - meanX) * (point[1] - meanY)) / points.length;
      }
      const half = (sxx + syy) / 2;
      const delta = Math.hypot((sxx - syy) / 2, sxy);
      const a = sigmas * Math.sqrt(Math.max(half + delta, 0));
      const b = sigmas * Math.sqrt(Math.max(half - delta, 0));
      const theta = 0.5 * Math.atan2(2 * sxy, sxx - syy);
      const ring = [];
      for (let k = 0; k < AREA_OUTLINE_POINTS; k++) {
        const angle = (k / AREA_OUTLINE_POINTS) * 2 * Math.PI;
        const u = a * Math.cos(angle);
        const v = b * Math.sin(angle);
        ring.push([
          (meanY + u * Math.sin(theta) + v * Math.cos(theta)) / NM_PER_DEGREE,
          (meanX + u * Math.cos(theta) - v * Math.sin(theta)) / drift.kx,
        ]);
      }
      return ring;
    }

    /* Draw the simulated positions chosen with showParticles and the search area around them, as soon as they are loaded */
    function drawParticles() {
      if (drift === null || particleView === null) return;
      const particles = particlesAt(particleView.time);
      particleLayer.clearLayers();
      areaLayer.clearLayers();
      const outline = particleView.containment === null ? null : areaOutline(particles.afloat, particleView.containment);
      if (outline !== null) L.polygon(outline, AREA_STYLE).addTo(areaLayer);
      for (const position of particles.stranded) L.circleMarker(position, STRANDED_STYLE).addTo(particleLayer);
      for (const position of particles.afloat) L.circleMarker(position, AFLOAT_STYLE).addTo(particleLayer);
      const strandedNote =
        particles.stranded.length === 0
          ? ""
          : " Grey rings: " +
            particles.stranded.length +
            " of " +
            (particles.stranded.length + particles.afloat.length) +
            " simulated objects have stranded by then and are not part of the search.";
      legend.textContent = particleView.describe(particles) + strandedNote;
      if (plans === null ? !fittedSimulation : !fittedPlan) {
        fitAll();
        fittedSimulation = true;
        fittedPlan = plans !== null;
      }
    }

    /*
     * Show the simulated positions at a time in milliseconds since the epoch (the end of the simulation if null).
     * `describe` returns the legend for the positions. The search area which contains the share `containment`
     * (between 0 and 1) of the positions afloat is drawn around them, unless it is null.
     */
    function showParticles(time, describe, containment) {
      particleView = { time: time, describe: describe, containment: containment };
      drawParticles();
    }

    /* Load the simulated positions at all time steps, so that the time slider works without further requests */
    function loadDrift() {
      request("drift", "drift/", {})
        .then((response) => {
          const particleCount = Math.max(response.particles.length, 1);
          drift = {
            // Nautical miles per degree of longitude at the mean seeding position, like the local plane of the API
            kx:
              NM_PER_DEGREE *
              Math.cos(
                (response.particles.reduce((sum, particle) => sum + particle.positions[0][1], 0) / particleCount) *
                  (Math.PI / 180),
              ),
            times: response.times.map((time) => Date.parse(time)),
            particles: response.particles.map((particle) => ({
              positions: particle.positions,
              afloatUntil: particle.afloat_until === null ? Infinity : Date.parse(particle.afloat_until),
            })),
          };
          drawParticles();
        })
        .catch((error) => {
          if (error.name !== "AbortError") setMessage(warning, "The simulated positions could not be loaded.");
        });
    }

    /* The time chosen with the time slider in milliseconds since the epoch */
    function timelineValue() {
      return Math.min(timelineStart + Number(timeline.value) * TIMELINE_STEP, timelineEnd);
    }

    /*
     * The expected position of the vessel at a time, if it sails the pattern as planned.
     * Returns the position and a description of what the vessel is doing.
     */
    function vesselAt(pattern, time) {
      const stops = [{ latitude: Number(query.latitude), longitude: Number(query.longitude), time: timelineStart }].concat(
        pattern.waypoints.map((waypoint) => ({
          latitude: waypoint.latitude,
          longitude: waypoint.longitude,
          time: Date.parse(waypoint.time),
          name: waypoint.name,
        })),
      );
      const last = stops[stops.length - 1];
      for (let index = 1; index < stops.length; index++) {
        const from = stops[index - 1];
        const to = stops[index];
        if (time >= to.time) continue;
        const fraction = Math.max(0, (time - from.time) / (to.time - from.time));
        return {
          position: [
            from.latitude + (to.latitude - from.latitude) * fraction,
            from.longitude + (to.longitude - from.longitude) * fraction,
          ],
          activity: index === 1 ? "in transit to the commence search point" : "searching, next waypoint " + to.name,
        };
      }
      return { position: [last.latitude, last.longitude], activity: "end of search" };
    }

    /* Show the expected position of the vessel at the time chosen with the time slider */
    function showExpectedVessel(pattern) {
      const time = timelineValue();
      const vessel = vesselAt(pattern, time);
      expectedLayer.clearLayers();
      L.circleMarker(vessel.position, EXPECTED_STYLE).bindTooltip("Expected vessel position").addTo(expectedLayer);
      timelineTime.textContent =
        formatUtc(new Date(time).toISOString()) +
        " – " +
        formatDuration((time - timelineStart) / MS_PER_HOUR) +
        " after the time of the vessel position, " +
        vessel.activity;
    }

    /* Show the simulated positions at the time chosen with the time slider */
    function showTimelineParticles(pattern) {
      const time = timelineValue();
      showParticles(
        time,
        () =>
          "Red dots: simulated positions at " +
          formatUtc(new Date(time).toISOString()) +
          ". Orange: expected position of the vessel at that time." +
          (pattern.search_area
            ? " Red outline: search area at that time."
            : "") +
          " Dashed: transit. Blue: search track over ground.",
        pattern.search_area ? Number(query.containment) / 100 : null,
      );
    }

    /* Show the expected position of the vessel and the simulated positions at the time chosen with the time slider */
    function showTimeline() {
      const selected = plans && plans.patterns.find((pattern) => pattern.id === selectedId);
      if (!selected || !selected.ok) return;
      showExpectedVessel(selected);
      showTimelineParticles(selected);
    }

    function stopPlayback() {
      if (playbackFrame !== null) cancelAnimationFrame(playbackFrame);
      playbackFrame = null;
      playButton.textContent = "▶";
      playButton.title = "Play";
      playButton.setAttribute("aria-label", "Play");
    }

    /* Move the time slider according to the time passed since the playback started, until the end of the search */
    function playbackTick(clock) {
      const max = Number(timeline.max);
      const value = Math.min(
        playbackStartValue + Math.floor(((clock - playbackStartClock) / 1000) * PLAYBACK_STEPS_PER_SECOND),
        max,
      );
      if (value !== Number(timeline.value)) {
        timeline.value = value;
        showTimeline();
      }
      if (value >= max) {
        stopPlayback();
        return;
      }
      playbackFrame = requestAnimationFrame(playbackTick);
    }

    /* Play the time slider from its position, or from the vessel position if it is at the end of the search */
    function startPlayback() {
      if (timeline.disabled) return;
      if (Number(timeline.value) >= Number(timeline.max)) {
        timeline.value = 0;
        showTimeline();
      }
      playbackStartValue = Number(timeline.value);
      playbackStartClock = performance.now();
      playButton.textContent = "⏸";
      playButton.title = "Pause";
      playButton.setAttribute("aria-label", "Pause");
      playbackFrame = requestAnimationFrame(playbackTick);
    }

    /* Let the time slider cover the pattern and move it to the end of the search, or disable it without pattern */
    function resetTimeline(pattern) {
      stopPlayback();
      expectedLayer.clearLayers();
      playButton.disabled = pattern === null;
      if (pattern === null) {
        timeline.max = 0;
        timeline.value = 0;
        timeline.disabled = true;
        timelineTime.textContent = "–";
        return;
      }
      timelineStart = Date.parse(query.time);
      timelineEnd = Math.max(Date.parse(pattern.search_end), timelineStart);
      timeline.max = Math.ceil((timelineEnd - timelineStart) / TIMELINE_STEP);
      timeline.value = timeline.max;
      timeline.disabled = false;
      showExpectedVessel(pattern);
      showTimelineParticles(pattern);
    }

    function showEndOfSimulation() {
      showParticles(
        null,
        (particles) =>
          "Red dots: simulated positions at the end of the simulation (" + formatUtc(particles.time) + ").",
        null,
      );
    }

    function selectPattern(id) {
      selectedId = id;
      if (plans === null) fillSummary(null);
      else show();
      // Showing rebuilds the rows, so give the focus back to the chosen one
      const row = summary.querySelector('tr[data-pattern="' + id + '"]');
      if (row) row.focus();
    }

    /* The rows of the pattern table select the pattern shown on the map */
    function fillSummary(patterns) {
      const names = patterns || Array.from(summary.rows, (row) => ({ id: row.dataset.pattern, name: row.dataset.name }));
      summary.replaceChildren();
      for (const pattern of names) {
        const row = summary.insertRow();
        row.dataset.pattern = pattern.id;
        row.dataset.name = pattern.name;
        row.tabIndex = 0;
        row.setAttribute("aria-selected", pattern.id === selectedId ? "true" : "false");
        if (pattern.id === selectedId) row.className = "sp-selected";
        row.addEventListener("click", () => selectPattern(pattern.id));
        row.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            selectPattern(pattern.id);
          }
        });
        let cells = [pattern.name, "–", "–", "–", "–", "–", "–"];
        if (patterns !== null) {
          cells = pattern.ok
            ? [
                pattern.name,
                formatDuration(pattern.transit_hours),
                formatDuration(pattern.search_hours),
                formatDuration(pattern.total_hours),
                formatUtc(pattern.search_end),
                pattern.track_length.toFixed(1) + " nm",
                Math.round(pattern.swept_share * 100) + " %",
              ]
            : [pattern.name, pattern.reason];
        }
        cells.forEach((text, index) => {
          const cell = row.insertCell();
          cell.textContent = text;
          if (cells.length === 2 && index === 1) cell.colSpan = 6;
        });
      }
    }

    function fillWaypoints(pattern) {
      waypointTable.replaceChildren();
      for (const waypoint of pattern.waypoints) {
        const row = waypointTable.insertRow();
        [
          waypoint.name,
          formatAngle(waypoint.latitude, "N", "S"),
          formatAngle(waypoint.longitude, "E", "W"),
          waypoint.course === null ? "–" : String(Math.round(waypoint.course) % 360).padStart(3, "0") + "°",
          waypoint.distance.toFixed(2) + " nm",
          formatUtc(waypoint.time),
        ].forEach((text) => {
          row.insertCell().textContent = text;
        });
      }
    }

    function drawPlan(vessel, pattern) {
      const route = pattern.waypoints.map((waypoint) => [waypoint.latitude, waypoint.longitude]);
      L.polyline([vessel, route[0]], { color: "#1a2e4a", weight: 2, dashArray: "6 6" }).addTo(planLayer);
      L.polyline(route, { color: "#2e86c1", weight: 3 }).addTo(planLayer);
      L.circleMarker(route[0], { radius: 6, color: "#1e8449", fillOpacity: 1 })
        .bindTooltip("Commence search point")
        .addTo(planLayer);
      L.circleMarker(route[route.length - 1], { radius: 5, color: "#2e86c1", fillOpacity: 1 })
        .bindTooltip("End of search")
        .addTo(planLayer);
    }

    function clearPlan() {
      plans = null;
      resetTimeline(null);
      planLayer.clearLayers();
      waypointTable.replaceChildren();
      setMessage(warning, "");
      exportButtons.forEach((button) => {
        button.disabled = true;
      });
    }

    /* Show the plans received from the API with the selected pattern on the map */
    function show() {
      const selected = plans.patterns.find((pattern) => pattern.id === selectedId);
      const vessel = [Number(query.latitude), Number(query.longitude)];
      fillSummary(plans.patterns);
      planLayer.clearLayers();
      waypointTable.replaceChildren();
      exportButtons.forEach((button) => {
        button.disabled = !selected.ok;
      });
      L.circleMarker(vessel, { radius: 7, color: "#1a2e4a", fillColor: "#f1c40f", fillOpacity: 1 })
        .bindTooltip("Vessel")
        .addTo(planLayer);

      const messages = [];
      if (plans.vessel_before_simulation) {
        messages.push("The vessel position is from before the start of the simulation.");
      }
      if (!selected.ok) {
        messages.push(selected.reason);
        resetTimeline(null);
        showEndOfSimulation();
      } else {
        drawPlan(vessel, selected);
        fillWaypoints(selected);
        resetTimeline(selected);
        if (selected.beyond_simulation) {
          messages.push(
            "This pattern needs drift data until " +
              formatUtc(selected.required_until) +
              ", but the simulation ends at " +
              formatUtc(plans.simulation_end) +
              ". The drift is assumed to stop there, so the plan is unreliable. Run a simulation with a duration of at least " +
              Math.ceil(selected.required_duration_hours) +
              " hours.",
          );
        }
      }
      setMessage(warning, messages.join(" "));
    }

    /* Request the patterns for the values of the form */
    function update() {
      clearTimeout(inputTimer);
      const values = readInputs();
      const problem = validate(values);
      if (problem !== "") {
        if (controllers.patterns) controllers.patterns.abort();
        clearPlan();
        fillSummary(null);
        setMessage(status, problem);
        showEndOfSimulation();
        return;
      }
      const parameters = {
        latitude: values.latitude,
        longitude: values.longitude,
        time: new Date(values.time).toISOString(),
        speed: values.speed,
        spacing: values.spacing,
        sweep_width: values.sweepWidth,
        containment: values.containment,
      };
      setMessage(status, "Calculating search patterns …");
      request("patterns", "search-patterns/", parameters)
        .then((response) => {
          plans = response;
          query = parameters;
          setMessage(status, "");
          show();
        })
        .catch((error) => {
          if (error.name === "AbortError") return;
          clearPlan();
          fillSummary(null);
          setMessage(status, error.message);
          showEndOfSimulation();
        });
    }

    /* Download the selected pattern as GPX route, calculated from the same values as the plans shown */
    function download(opencpn) {
      if (plans === null) return;
      const parameters = new URLSearchParams(query);
      if (opencpn) parameters.set("opencpn", "true");
      const url = container.dataset.apiUrl + "search-patterns/" + selectedId + "/gpx/?" + parameters;
      fetch(url, { credentials: "same-origin" })
        .then((response) => {
          if (!response.ok) throw new Error("download");
          const disposition = response.headers.get("Content-Disposition") || "";
          const filename = (disposition.match(/filename="([^"]+)"/) || [null, "search-pattern.gpx"])[1];
          return response.blob().then((blob) => {
            const link = document.createElement("a");
            link.href = URL.createObjectURL(blob);
            link.download = filename;
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
          });
        })
        .catch(() => setMessage(warning, "The GPX file could not be downloaded."));
    }

    inputs.time.value = inputTimeValue(Date.now());
    Object.values(inputs).forEach((input) => {
      if (input === inputs.background) return;
      input.addEventListener("input", () => {
        // The plans shown do not match the form any more
        exportButtons.forEach((button) => {
          button.disabled = true;
        });
        clearTimeout(inputTimer);
        inputTimer = setTimeout(update, INPUT_DELAY);
      });
    });
    inputs.background.addEventListener("change", () => {
      if (inputs.background.checked) {
        backgroundLayer =
          backgroundLayer ||
          L.tileLayer.wms(container.dataset.backgroundUrl, {
            layers: container.dataset.backgroundLayers,
            format: "image/png",
            attribution: container.dataset.backgroundAttribution,
          });
        backgroundLayer.addTo(map);
        backgroundLayer.bringToBack();
      } else if (backgroundLayer !== null) {
        map.removeLayer(backgroundLayer);
      }
    });
    timeline.addEventListener("input", () => {
      // A running playback continues from the position chosen by hand
      playbackStartValue = Number(timeline.value);
      playbackStartClock = performance.now();
      showTimeline();
    });
    playButton.addEventListener("click", () => {
      if (playbackFrame === null) {
        startPlayback();
      } else {
        stopPlayback();
      }
    });
    element("sp-now").addEventListener("click", () => {
      inputs.time.value = inputTimeValue(Date.now());
      update();
    });
    element("sp-fit").addEventListener("click", fitAll);
    exportButtons[0].addEventListener("click", () => download(false));
    exportButtons[1].addEventListener("click", () => download(true));
    const gpsButton = element("sp-gps");
    if (!navigator.geolocation) gpsButton.hidden = true;
    gpsButton.addEventListener("click", () => {
      navigator.geolocation.getCurrentPosition(
        (location) => {
          inputs.latitude.value = location.coords.latitude.toFixed(5);
          inputs.longitude.value = location.coords.longitude.toFixed(5);
          // Speed over ground is reported in metres per second
          if (location.coords.speed > 0.5) inputs.speed.value = (location.coords.speed * 1.943844).toFixed(1);
          inputs.time.value = inputTimeValue(location.timestamp);
          fittedPlan = false;
          update();
        },
        () => setMessage(warning, "The position of this device could not be determined."),
        { enableHighAccuracy: true, timeout: 15000 },
      );
    });
    map.on("click", (event) => {
      inputs.latitude.value = event.latlng.lat.toFixed(5);
      inputs.longitude.value = event.latlng.lng.toFixed(5);
      update();
    });

    // The simulated trajectories are only drawn, the patterns do not depend on this download
    fetch(container.dataset.geojsonUrl, { credentials: "same-origin" })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error("download"))))
      .then((geojson) => {
        trackLayer.addData(geojson);
        if (!fittedPlan) fitAll();
      })
      .catch(() => setMessage(warning, "The simulated trajectories could not be loaded."));

    loadDrift();
    update();
  }

  document.addEventListener("DOMContentLoaded", () => {
    const container = document.getElementById("search-pattern");
    if (container) initialise(container);
  });
})();
