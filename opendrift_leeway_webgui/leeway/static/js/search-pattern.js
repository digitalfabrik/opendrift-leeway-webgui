/*
 * Search pattern planning for Leeway simulations.
 *
 * The first part (SearchPattern) is pure mathematics without any DOM access.
 * The second part wires it to the form and the Leaflet map of the search pattern view.
 *
 * Units: nautical miles, knots and hours (relative to the first simulation time step).
 * Positions are projected to a local flat east/north plane around the seeding position.
 */
(function (root) {
  "use strict";

  const NM_PER_DEGREE = 60;
  const MS_PER_HOUR = 3600000;
  const MAX_WAYPOINTS = 400;

  /* ── Model ───────────────────────────────────────────────────── */

  /**
   * Times (ms) of the positions of a trajectory and the time at which it stranded (null if
   * it did not). The positions are `time_step` seconds apart, starting at `start_time`.
   * Results of older simulations have one timestamp per position and a stranded flag instead.
   * Returns null if the feature has no usable times.
   */
  function trackTimes(properties, count) {
    let ms = null;
    if (Array.isArray(properties.times)) {
      if (properties.times.length !== count) return null;
      ms = properties.times.map((time) => Date.parse(time));
    } else {
      const start = Date.parse(properties.start_time);
      const step = Number(properties.time_step) * 1000;
      if (Number.isNaN(start) || !(step > 0)) return null;
      ms = Array.from({ length: count }, (unused, k) => Math.round(start + k * step));
    }
    if (count === 0 || ms.some(Number.isNaN)) return null;
    let stranded = null;
    if (typeof properties.stranded_time === "string") {
      stranded = Date.parse(properties.stranded_time);
      if (Number.isNaN(stranded)) stranded = ms[count - 1];
    } else if (properties.stranded === true) {
      stranded = ms[count - 1];
    }
    return { ms: ms, stranded: stranded };
  }

  /**
   * Convert the simulation GeoJSON into particle positions on a common time grid.
   * A particle is afloat until it strands or its trajectory ends before the simulation
   * does. Up to that time it is part of the pattern calculation like any other particle.
   * From then on it stays at its last position for display but is left out.
   */
  function parseGeojson(geojson) {
    if (!geojson || geojson.type !== "FeatureCollection" || !Array.isArray(geojson.features)) {
      throw new Error("no-times");
    }
    const tracks = [];
    const timeSet = new Set();
    for (const feature of geojson.features) {
      const geometry = feature && feature.geometry;
      if (!geometry || geometry.type !== "LineString" || !Array.isArray(geometry.coordinates)) continue;
      const times = trackTimes(feature.properties || {}, geometry.coordinates.length);
      if (times === null) continue;
      times.ms.forEach((value) => timeSet.add(value));
      tracks.push({ ms: times.ms, coordinates: geometry.coordinates, stranded: times.stranded });
    }
    if (tracks.length === 0) throw new Error("no-times");
    const grid = Array.from(timeSet).sort((a, b) => a - b);
    if (grid.length < 2) throw new Error("too-short");
    const indexOf = new Map(grid.map((value, index) => [value, index]));

    let lon0 = 0;
    let lat0 = 0;
    for (const track of tracks) {
      lon0 += track.coordinates[0][0] / tracks.length;
      lat0 += track.coordinates[0][1] / tracks.length;
    }
    const model = {
      t0: grid[0],
      hours: grid.map((value) => (value - grid[0]) / MS_PER_HOUR),
      n: grid.length,
      lon0: lon0,
      lat0: lat0,
      kx: NM_PER_DEGREE * Math.cos((lat0 * Math.PI) / 180),
      px: [],
      py: [],
      // Time (hours) from which each particle is no longer afloat, Infinity if it drifts until the end
      afloatUntil: [],
      meanX: new Float64Array(grid.length),
      meanY: new Float64Array(grid.length),
      tracks: tracks.map((track) => track.coordinates),
    };
    for (const track of tracks) {
      const x = new Float64Array(model.n).fill(NaN);
      const y = new Float64Array(model.n).fill(NaN);
      track.ms.forEach((value, k) => {
        const point = project(model, track.coordinates[k][0], track.coordinates[k][1]);
        x[indexOf.get(value)] = point.x;
        y[indexOf.get(value)] = point.y;
      });
      let first = 0;
      while (Number.isNaN(x[first])) first += 1;
      for (let i = 0; i < model.n; i += 1) {
        if (Number.isNaN(x[i])) {
          const source = i < first ? first : i - 1;
          x[i] = x[source];
          y[i] = y[source];
        }
      }
      model.px.push(x);
      model.py.push(y);
      const last = track.ms[track.ms.length - 1];
      let until = Infinity;
      if (track.stranded !== null) until = Math.min(track.stranded, last);
      else if (last < grid[grid.length - 1]) until = last;
      model.afloatUntil.push((until - grid[0]) / MS_PER_HOUR);
    }
    // The datum is the mean of the particles afloat. If none is left, it stays where it was.
    for (let i = 0; i < model.n; i += 1) {
      let count = 0;
      for (let p = 0; p < model.px.length; p += 1) {
        if (model.hours[i] < model.afloatUntil[p]) {
          model.meanX[i] += model.px[p][i];
          model.meanY[i] += model.py[p][i];
          count += 1;
        }
      }
      model.meanX[i] = count > 0 ? model.meanX[i] / count : model.meanX[i - 1];
      model.meanY[i] = count > 0 ? model.meanY[i] / count : model.meanY[i - 1];
    }
    return model;
  }

  function project(model, lon, lat) {
    return { x: (lon - model.lon0) * model.kx, y: (lat - model.lat0) * NM_PER_DEGREE };
  }

  function unproject(model, point) {
    return { lon: model.lon0 + point.x / model.kx, lat: model.lat0 + point.y / NM_PER_DEGREE };
  }

  function endHours(model) {
    return model.hours[model.n - 1];
  }

  /** Find the time step interval containing t. Times outside the simulation are clamped. */
  function locate(model, t) {
    const hours = model.hours;
    if (t <= hours[0]) return { i: 0, f: 0 };
    if (t >= hours[model.n - 1]) return { i: model.n - 2, f: 1 };
    let low = 0;
    let high = model.n - 1;
    while (high - low > 1) {
      const middle = (low + high) >> 1;
      if (hours[middle] <= t) low = middle;
      else high = middle;
    }
    return { i: low, f: (t - hours[low]) / (hours[high] - hours[low]) };
  }

  function interpolate(array, location) {
    return array[location.i] + (array[location.i + 1] - array[location.i]) * location.f;
  }

  /** Mean particle position (datum) at time t. */
  function datumAt(model, t) {
    const location = locate(model, t);
    return { x: interpolate(model.meanX, location), y: interpolate(model.meanY, location) };
  }

  function particlesAt(model, t, afloat) {
    const location = locate(model, t);
    const points = [];
    for (let p = 0; p < model.px.length; p += 1) {
      if (t < model.afloatUntil[p] === afloat) {
        points.push({ x: interpolate(model.px[p], location), y: interpolate(model.py[p], location) });
      }
    }
    return points;
  }

  /** Positions of the particles still afloat at time t. */
  function cloudAt(model, t) {
    return particlesAt(model, t, true);
  }

  /** Positions of the particles that stranded (or otherwise left the simulation) by time t. */
  function strandedAt(model, t) {
    return particlesAt(model, t, false);
  }

  /**
   * Mean, standard deviations along the principal axes and orientation of the particles afloat.
   * Returns null if no particle is afloat at time t.
   */
  function cloudStats(model, t) {
    const points = cloudAt(model, t);
    if (points.length === 0) return null;
    const mean = { x: 0, y: 0 };
    for (const point of points) {
      mean.x += point.x / points.length;
      mean.y += point.y / points.length;
    }
    let sxx = 0;
    let syy = 0;
    let sxy = 0;
    for (const point of points) {
      sxx += (point.x - mean.x) ** 2 / points.length;
      syy += (point.y - mean.y) ** 2 / points.length;
      sxy += ((point.x - mean.x) * (point.y - mean.y)) / points.length;
    }
    const half = (sxx + syy) / 2;
    const delta = Math.sqrt(((sxx - syy) / 2) ** 2 + sxy ** 2);
    return {
      mean: mean,
      sigma1: Math.sqrt(Math.max(half + delta, 0)),
      sigma2: Math.sqrt(Math.max(half - delta, 0)),
      theta: 0.5 * Math.atan2(2 * sxy, sxx - syy),
    };
  }

  /** Direction (mathematical angle) in which the datum drifts at time t. */
  function driftDirection(model, t, fallback) {
    const before = datumAt(model, t - 0.25);
    const after = datumAt(model, t + 0.25);
    if (Math.hypot(after.x - before.x, after.y - before.y) < 1e-6) return fallback;
    return Math.atan2(after.y - before.y, after.x - before.x);
  }

  /* ── Vessel movement ─────────────────────────────────────────── */

  /**
   * Time at which a vessel leaving `from` at `tStart` with `speed` meets a moving target.
   * Solves |target(t) - from| = speed * (t - tStart). Returns null if the target is not reached.
   */
  function intercept(from, tStart, target, speed) {
    let t = tStart;
    for (let iteration = 0; iteration < 200; iteration += 1) {
      const point = target(t);
      const next = tStart + Math.hypot(point.x - from.x, point.y - from.y) / speed;
      if (!Number.isFinite(next) || next - tStart > 1000) return null;
      if (Math.abs(next - t) < 1e-6) return next;
      t = next;
    }
    return null;
  }

  /**
   * Sail the waypoints one after another. Waypoints are offsets to the drifting datum
   * unless they are marked as `fixed` (ground coordinates).
   */
  function sail(model, vessel, waypoints) {
    let position = { x: vessel.x, y: vessel.y };
    let t = vessel.t;
    const points = [];
    for (const waypoint of waypoints) {
      const target = waypoint.fixed
        ? () => waypoint
        : (time) => {
            const datum = datumAt(model, time);
            return { x: datum.x + waypoint.x, y: datum.y + waypoint.y };
          };
      const arrival = intercept(position, t, target, vessel.speed);
      if (arrival === null) return null;
      const point = target(arrival);
      position = { x: point.x, y: point.y };
      t = arrival;
      points.push({ x: position.x, y: position.y, t: t });
    }
    return points;
  }

  /* ── Pattern geometry (offsets to the datum) ─────────────────── */

  function polar(radius, angle) {
    return { x: radius * Math.cos(angle), y: radius * Math.sin(angle) };
  }

  /** Sector search (VS): three passes through the datum, all turns 120° to starboard. */
  function sectorPattern(context) {
    const radius = context.a;
    const degrees = [0, 60, 240, 300, 120, 180];
    const waypoints = [{ x: 0, y: 0 }];
    for (const degree of degrees) {
      waypoints.push(polar(radius, context.drift - (degree * Math.PI) / 180));
    }
    waypoints.push({ x: 0, y: 0 });
    return [waypoints];
  }

  /** Expanding square (SS): legs S, S, 2S, 2S, ... turning to starboard, first leg along the drift. */
  function expandingSquarePattern(context) {
    const rounds = Math.max(1, Math.ceil((2 * context.a) / context.spacing));
    const lengths = [];
    for (let k = 1; k <= rounds; k += 1) lengths.push(k, k);
    lengths.push(rounds);
    const waypoints = [{ x: 0, y: 0 }];
    let heading = context.drift;
    let x = 0;
    let y = 0;
    for (const length of lengths) {
      x += length * context.spacing * Math.cos(heading);
      y += length * context.spacing * Math.sin(heading);
      waypoints.push({ x: x, y: y });
      heading -= Math.PI / 2;
    }
    return [waypoints];
  }

  /**
   * Ladder of parallel legs covering a rectangle. Returns the four variants
   * starting in each corner. `along` is the rectangle side parallel to the legs.
   */
  function ladderPatterns(along, across, spacing, angle) {
    const legs = Math.max(1, Math.ceil(across / spacing));
    const halfLeg = Math.max(along / 2 - spacing / 2, spacing / 4);
    const variants = [];
    for (const flipU of [1, -1]) {
      for (const flipV of [1, -1]) {
        const waypoints = [];
        for (let i = 0; i < legs; i += 1) {
          const v = (i - (legs - 1) / 2) * spacing * flipV;
          const side = (i % 2 === 0 ? -1 : 1) * flipU;
          for (const u of [side * halfLeg, -side * halfLeg]) {
            waypoints.push({
              x: u * Math.cos(angle) - v * Math.sin(angle),
              y: u * Math.sin(angle) + v * Math.cos(angle),
            });
          }
        }
        variants.push(waypoints);
      }
    }
    return variants;
  }

  /** Parallel sweep (PS): legs parallel to the long side of the search area. */
  function parallelSweepPattern(context) {
    return ladderPatterns(2 * context.a, 2 * context.b, context.spacing, context.theta);
  }

  /** Creeping line (CS): legs parallel to the short side of the search area. */
  function creepingLinePattern(context) {
    return ladderPatterns(2 * context.b, 2 * context.a, context.spacing, context.theta + Math.PI / 2);
  }

  /** Simplify a polyline (Douglas-Peucker). */
  function simplify(points, tolerance) {
    if (points.length < 3) return points.slice();
    const first = points[0];
    const last = points[points.length - 1];
    const length = Math.hypot(last.x - first.x, last.y - first.y);
    let worst = 0;
    let index = 0;
    for (let i = 1; i < points.length - 1; i += 1) {
      const distance =
        length < 1e-9
          ? Math.hypot(points[i].x - first.x, points[i].y - first.y)
          : Math.abs((last.x - first.x) * (first.y - points[i].y) - (first.x - points[i].x) * (last.y - first.y)) /
            length;
      if (distance > worst) {
        worst = distance;
        index = i;
      }
    }
    if (worst <= tolerance) return [first, last];
    const head = simplify(points.slice(0, index + 1), tolerance);
    return head.slice(0, -1).concat(simplify(points.slice(index), tolerance));
  }

  /** Shift a polyline sideways (positive offsets to port of the direction of travel). */
  function offsetLine(points, offset) {
    return points.map((point, i) => {
      const previous = points[Math.max(i - 1, 0)];
      const next = points[Math.min(i + 1, points.length - 1)];
      const length = Math.hypot(next.x - previous.x, next.y - previous.y) || 1;
      return {
        x: point.x - ((next.y - previous.y) / length) * offset,
        y: point.y + ((next.x - previous.x) / length) * offset,
        fixed: true,
      };
    });
  }

  /**
   * Track line search (TS): from the present datum back along the simulated mean
   * drift track to the seeding position and return on the other side of the track.
   * These waypoints are fixed over ground.
   */
  function trackLineWaypoints(model, tArrival, spacing) {
    const location = locate(model, tArrival);
    const track = [datumAt(model, tArrival)];
    for (let i = location.i; i >= 0; i -= 1) {
      track.push({ x: model.meanX[i], y: model.meanY[i] });
    }
    const line = simplify(track, spacing / 4);
    const lineLength = line.reduce(
      (sum, point, i) => (i === 0 ? 0 : sum + Math.hypot(point.x - line[i - 1].x, point.y - line[i - 1].y)),
      0,
    );
    if (lineLength < spacing / 2) return null;
    return offsetLine(line, spacing / 2).concat(offsetLine(line, -spacing / 2).reverse());
  }

  /* ── Evaluation ──────────────────────────────────────────────── */

  /** Smallest distance of the straight line from a to b to the origin. */
  function distanceToOrigin(ax, ay, bx, by) {
    const dx = bx - ax;
    const dy = by - ay;
    const squared = dx * dx + dy * dy;
    const f = squared < 1e-12 ? 0 : Math.min(1, Math.max(0, -(ax * dx + ay * dy) / squared));
    return Math.hypot(ax + f * dx, ay + f * dy);
  }

  /**
   * Share of the particles afloat at the start of the search that come within half the
   * sweep width of the vessel while it sails the search legs. Vessel and particles both
   * move. A particle that strands during the search can only be found before it strands.
   */
  function sweptShare(model, points, sweepWidth) {
    const count = model.px.length;
    const afloat = model.afloatUntil.filter((until) => points[0].t < until).length;
    if (afloat === 0) return 0;
    const closest = new Float64Array(count).fill(Infinity);
    for (let j = 0; j + 1 < points.length; j += 1) {
      const start = points[j];
      const end = points[j + 1];
      const breaks = [start.t];
      for (const hour of model.hours) {
        if (hour > start.t && hour < end.t) breaks.push(hour);
      }
      breaks.push(end.t);
      const vesselAt = (t) => {
        const f = end.t > start.t ? (t - start.t) / (end.t - start.t) : 0;
        return { x: start.x + (end.x - start.x) * f, y: start.y + (end.y - start.y) * f };
      };
      for (let k = 0; k + 1 < breaks.length; k += 1) {
        const vesselA = vesselAt(breaks[k]);
        const vesselB = vesselAt(breaks[k + 1]);
        const locationA = locate(model, breaks[k]);
        const locationB = locate(model, breaks[k + 1]);
        for (let p = 0; p < count; p += 1) {
          if (breaks[k] >= model.afloatUntil[p]) continue;
          const distance = distanceToOrigin(
            interpolate(model.px[p], locationA) - vesselA.x,
            interpolate(model.py[p], locationA) - vesselA.y,
            interpolate(model.px[p], locationB) - vesselB.x,
            interpolate(model.py[p], locationB) - vesselB.y,
          );
          if (distance < closest[p]) closest[p] = distance;
        }
      }
    }
    let swept = 0;
    for (let p = 0; p < count; p += 1) {
      if (closest[p] <= sweepWidth / 2) swept += 1;
    }
    return swept / afloat;
  }

  function pathLength(points) {
    let length = 0;
    for (let j = 0; j + 1 < points.length; j += 1) {
      length += Math.hypot(points[j + 1].x - points[j].x, points[j + 1].y - points[j].y);
    }
    return length;
  }

  const PATTERNS = [
    { id: "expanding-square", name: "Expanding square (SS)", build: expandingSquarePattern },
    { id: "sector", name: "Sector search (VS)", build: sectorPattern },
    { id: "parallel-sweep", name: "Parallel sweep (PS)", build: parallelSweepPattern },
    { id: "creeping-line", name: "Creeping line (CS)", build: creepingLinePattern },
    { id: "track-line", name: "Track line (TS)", build: null },
  ];

  const STRANDED_REASON = "All simulated objects have stranded by the time of the search.";

  /**
   * Plan one pattern.
   *
   * vessel: {x, y, t, speed}; options: {spacing, sweepWidth, containment (0..1)}.
   * Returns {ok: false, reason} or the planned track with its times.
   */
  function plan(model, vessel, options, patternId) {
    const pattern = PATTERNS.find((candidate) => candidate.id === patternId);
    const tArrival = intercept(vessel, vessel.t, (time) => datumAt(model, time), vessel.speed);
    if (tArrival === null) return { ok: false, reason: "The vessel is too slow to reach the drifting object." };

    // The search area contains the requested share of a normal distribution fitted to the particles
    const sigmas = Math.sqrt(-2 * Math.log(1 - options.containment));
    let tReference = tArrival;
    let points = null;
    let stats = null;
    let area = null;
    let coversUntil = null;

    if (pattern.build === null) {
      const waypoints = trackLineWaypoints(model, tArrival, options.spacing);
      if (waypoints === null) return { ok: false, reason: "The drift track up to the arrival time is too short." };
      if (waypoints.length > MAX_WAYPOINTS) return { ok: false, reason: "Too many legs. Increase the track spacing." };
      points = sail(model, vessel, waypoints);
      if (points === null) return { ok: false, reason: "The vessel is too slow to sail this pattern." };
      stats = cloudStats(model, tArrival);
      if (stats === null) return { ok: false, reason: STRANDED_REASON };
      coversUntil = tArrival;
    } else {
      // The area depends on the time of the search and vice versa, so iterate a few times
      for (let iteration = 0; iteration < 3; iteration += 1) {
        stats = cloudStats(model, tReference);
        if (stats === null) return { ok: false, reason: STRANDED_REASON };
        area = {
          a: Math.max(sigmas * stats.sigma1, options.spacing / 2),
          b: Math.max(sigmas * stats.sigma2, options.spacing / 2),
        };
        const context = {
          a: area.a,
          b: area.b,
          theta: stats.theta,
          drift: driftDirection(model, tReference, stats.theta),
          spacing: options.spacing,
        };
        let best = null;
        for (const waypoints of pattern.build(context)) {
          if (waypoints.length > MAX_WAYPOINTS) {
            return { ok: false, reason: "Too many legs. Increase the track spacing." };
          }
          const candidate = sail(model, vessel, waypoints);
          if (candidate === null) return { ok: false, reason: "The vessel is too slow to sail this pattern." };
          if (best === null || candidate[candidate.length - 1].t < best[best.length - 1].t) best = candidate;
        }
        points = best;
        tReference = (points[0].t + points[points.length - 1].t) / 2;
      }
      stats = cloudStats(model, tReference);
      if (stats === null) return { ok: false, reason: STRANDED_REASON };
      coversUntil = points[points.length - 1].t;
    }

    const tStart = points[0].t;
    const tEnd = points[points.length - 1].t;
    return {
      ok: true,
      id: pattern.id,
      name: pattern.name,
      points: points,
      transit: tStart - vessel.t,
      search: tEnd - tStart,
      total: tEnd - vessel.t,
      tStart: tStart,
      tEnd: tEnd,
      tReference: pattern.build === null ? tArrival : tReference,
      length: pathLength(points),
      swept: sweptShare(model, points, options.sweepWidth),
      stats: stats,
      area: area,
      sigmas: sigmas,
      // The simulation has to reach at least this far for the plan to be reliable
      requiredHours: coversUntil,
      beyondSimulation: coversUntil > endHours(model) + 1e-6,
    };
  }

  /* ── GPX export ──────────────────────────────────────────────── */

  function escapeXml(text) {
    return String(text).replace(/[<>&"']/g, (character) => "&#" + character.charCodeAt(0) + ";");
  }

  function isoTime(ms) {
    return new Date(ms).toISOString().slice(0, 19) + "Z";
  }

  /**
   * Export a planned pattern as GPX 1.1 route. The route starts at the commence search
   * point (CSP), followed by the waypoints of the pattern. The vessel position is not
   * part of the route, as plotters navigate to the first waypoint from where they are.
   *
   * options: {name, created (ms), opencpn (bool), guid (function returning a unique id)}.
   * With `opencpn`, the route carries the OpenCPN extensions (planned speed, departure, symbols).
   */
  function toGpx(model, vessel, result, options) {
    const routePoints = [];
    result.points.forEach((point, index) => {
      const name = index === 0 ? "CSP" : "WP" + String(index).padStart(2, "0");
      routePoints.push({ x: point.x, y: point.y, t: point.t, name: name });
    });
    const description =
      result.name +
      ", " +
      result.length.toFixed(1) +
      " nm search track at " +
      vessel.speed.toFixed(1) +
      " kn, search from " +
      isoTime(model.t0 + result.tStart * MS_PER_HOUR) +
      " to " +
      isoTime(model.t0 + result.tEnd * MS_PER_HOUR);
    const lines = ['<?xml version="1.0" encoding="UTF-8"?>'];
    lines.push(
      '<gpx version="1.1" creator="OpenDrift Leeway WebGUI" xmlns="http://www.topografix.com/GPX/1/1"' +
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"' +
        (options.opencpn ? ' xmlns:opencpn="http://www.opencpn.org"' : "") +
        ' xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/1/1/gpx.xsd">',
    );
    lines.push("  <metadata>");
    lines.push("    <name>" + escapeXml(options.name) + "</name>");
    lines.push("    <time>" + isoTime(options.created) + "</time>");
    lines.push("  </metadata>");
    lines.push("  <rte>");
    lines.push("    <name>" + escapeXml(options.name) + "</name>");
    lines.push("    <desc>" + escapeXml(description) + "</desc>");
    if (options.opencpn) {
      lines.push("    <extensions>");
      lines.push("      <opencpn:guid>" + escapeXml(options.guid()) + "</opencpn:guid>");
      lines.push("      <opencpn:viz>1</opencpn:viz>");
      lines.push("      <opencpn:start>CSP</opencpn:start>");
      lines.push("      <opencpn:end>" + routePoints[routePoints.length - 1].name + "</opencpn:end>");
      lines.push("      <opencpn:planned_speed>" + vessel.speed.toFixed(2) + "</opencpn:planned_speed>");
      lines.push(
        "      <opencpn:planned_departure>" +
          isoTime(model.t0 + result.tStart * MS_PER_HOUR) +
          "</opencpn:planned_departure>",
      );
      lines.push("      <opencpn:time_display>UTC</opencpn:time_display>");
      lines.push("    </extensions>");
    }
    for (const point of routePoints) {
      const position = unproject(model, point);
      lines.push('    <rtept lat="' + position.lat.toFixed(6) + '" lon="' + position.lon.toFixed(6) + '">');
      lines.push("      <time>" + isoTime(model.t0 + point.t * MS_PER_HOUR) + "</time>");
      lines.push("      <name>" + point.name + "</name>");
      if (options.opencpn) {
        lines.push("      <sym>diamond</sym>");
        lines.push("      <type>WPT</type>");
        lines.push("      <extensions>");
        lines.push("        <opencpn:guid>" + escapeXml(options.guid()) + "</opencpn:guid>");
        lines.push("        <opencpn:viz>1</opencpn:viz>");
        lines.push("        <opencpn:viz_name>1</opencpn:viz_name>");
        lines.push("      </extensions>");
      }
      lines.push("    </rtept>");
    }
    lines.push("  </rte>");
    lines.push("</gpx>");
    return lines.join("\n") + "\n";
  }

  const SearchPattern = {
    PATTERNS: PATTERNS,
    parseGeojson: parseGeojson,
    project: project,
    unproject: unproject,
    endHours: endHours,
    datumAt: datumAt,
    cloudAt: cloudAt,
    strandedAt: strandedAt,
    cloudStats: cloudStats,
    intercept: intercept,
    sail: sail,
    sectorPattern: sectorPattern,
    expandingSquarePattern: expandingSquarePattern,
    ladderPatterns: ladderPatterns,
    sweptShare: sweptShare,
    pathLength: pathLength,
    plan: plan,
    toGpx: toGpx,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = SearchPattern;
    return;
  }
  root.SearchPattern = SearchPattern;

  /* ── User interface ──────────────────────────────────────────── */

  function formatDuration(hours) {
    const minutes = Math.round(hours * 60);
    return Math.floor(minutes / 60) + " h " + String(minutes % 60).padStart(2, "0") + " min";
  }

  function formatUtc(ms) {
    return new Date(ms).toISOString().slice(0, 16).replace("T", " ") + " UTC";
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

  function initialise(container) {
    const L = root.L;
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

    let model = null;
    let fitted = false;
    // The plan shown at the moment, for the GPX export
    let current = null;
    // The pattern shown on the map, chosen by clicking a row of the pattern table
    let selectedId = "parallel-sweep";
    // Legend text about stranded objects, set when the particles are drawn
    let strandedNote = "";

    const map = L.map("sp-map", { preferCanvas: true, zoomSnap: 0.25 });
    map.setView([0, 0], 2);
    const graticuleLayer = L.layerGroup().addTo(map);
    const trackLayer = L.layerGroup().addTo(map);
    const planLayer = L.layerGroup().addTo(map);
    // The background map is only requested from the network when the user enables it
    let backgroundLayer = null;

    function toLatLng(point) {
      const position = SearchPattern.unproject(model, point);
      return [position.lat, position.lon];
    }

    function setMessage(target, text) {
      target.textContent = text;
      target.hidden = text === "";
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
        L.marker(position, {
          interactive: false,
          icon: L.divIcon({ className: "sp-graticule-label " + className, html: "", iconSize: null }),
        })
          .addTo(graticuleLayer)
          .getElement().textContent = text;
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
        containment: number(inputs.containment) / 100,
      };
    }

    function validate(values) {
      if (Number.isNaN(values.latitude) || Number.isNaN(values.longitude)) {
        return "Enter the vessel position or click on the map to set it.";
      }
      if (Math.abs(values.latitude) > 90 || Math.abs(values.longitude) > 180) return "The vessel position is invalid.";
      if (Number.isNaN(values.time)) return "Enter the time of the vessel position.";
      if (!(values.speed > 0)) return "Enter a vessel speed above 0 knots.";
      if (!(values.spacing > 0)) return "Enter a track spacing above 0 nautical miles.";
      if (!(values.sweepWidth > 0)) return "Enter a sweep width above 0 nautical miles.";
      if (!(values.containment > 0 && values.containment < 1)) return "The search area must be between 1 and 99 %.";
      return "";
    }

    function drawCloud(t, result) {
      const stranded = SearchPattern.strandedAt(model, t);
      for (const point of stranded) {
        L.circleMarker(toLatLng(point), {
          radius: 3,
          color: "#34495e",
          weight: 1.5,
          fill: false,
          interactive: false,
        }).addTo(planLayer);
      }
      strandedNote =
        stranded.length === 0
          ? ""
          : " Grey rings: " +
            stranded.length +
            " of " +
            model.px.length +
            " simulated objects have stranded by then and are not part of the search.";
      for (const point of SearchPattern.cloudAt(model, t)) {
        L.circleMarker(toLatLng(point), {
          radius: 2.5,
          color: "#c0392b",
          weight: 0,
          fillOpacity: 0.8,
          interactive: false,
        }).addTo(planLayer);
      }
      if (result && result.area) {
        const outline = [];
        for (let k = 0; k < 72; k += 1) {
          const angle = (k / 72) * 2 * Math.PI;
          const u = result.sigmas * result.stats.sigma1 * Math.cos(angle);
          const v = result.sigmas * result.stats.sigma2 * Math.sin(angle);
          outline.push(
            toLatLng({
              x: result.stats.mean.x + u * Math.cos(result.stats.theta) - v * Math.sin(result.stats.theta),
              y: result.stats.mean.y + u * Math.sin(result.stats.theta) + v * Math.cos(result.stats.theta),
            }),
          );
        }
        L.polygon(outline, { color: "#c0392b", weight: 1, fillOpacity: 0.05, interactive: false }).addTo(planLayer);
      }
    }

    function drawPlan(vessel, result) {
      const vesselLatLng = toLatLng(vessel);
      const route = result.points.map(toLatLng);
      L.polyline([vesselLatLng, route[0]], { color: "#1a2e4a", weight: 2, dashArray: "6 6" }).addTo(planLayer);
      L.polyline(route, { color: "#2e86c1", weight: 3 }).addTo(planLayer);
      L.circleMarker(route[0], { radius: 6, color: "#1e8449", fillOpacity: 1 })
        .bindTooltip("Commence search point")
        .addTo(planLayer);
      L.circleMarker(route[route.length - 1], { radius: 5, color: "#2e86c1", fillOpacity: 1 })
        .bindTooltip("End of search")
        .addTo(planLayer);
      return [vesselLatLng].concat(route);
    }

    function selectPattern(id) {
      selectedId = id;
      update();
      // Updating rebuilds the rows, so give the focus back to the chosen one
      const row = summary.querySelector('tr[data-pattern="' + id + '"]');
      if (row) row.focus();
    }

    /* The rows of the pattern table select the pattern shown on the map */
    function fillSummary(results) {
      summary.replaceChildren();
      for (const pattern of SearchPattern.PATTERNS) {
        const result = results === null ? null : results.find((candidate) => candidate.id === pattern.id);
        const row = summary.insertRow();
        row.dataset.pattern = pattern.id;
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
        if (result !== null) {
          cells = result.ok
            ? [
                pattern.name,
                formatDuration(result.transit),
                formatDuration(result.search),
                formatDuration(result.total),
                formatUtc(model.t0 + result.tEnd * MS_PER_HOUR),
                result.length.toFixed(1) + " nm",
                Math.round(result.swept * 100) + " %",
              ]
            : [pattern.name, result.reason];
        }
        cells.forEach((text, index) => {
          const cell = row.insertCell();
          cell.textContent = text;
          if (cells.length === 2 && index === 1) cell.colSpan = 6;
        });
      }
    }

    function fillWaypoints(vessel, result) {
      waypointTable.replaceChildren();
      let previous = vessel;
      result.points.forEach((point, index) => {
        const position = SearchPattern.unproject(model, point);
        const course = ((Math.atan2(point.x - previous.x, point.y - previous.y) * 180) / Math.PI + 360) % 360;
        const distance = Math.hypot(point.x - previous.x, point.y - previous.y);
        const row = waypointTable.insertRow();
        [
          index === 0 ? "CSP" : String(index),
          formatAngle(position.lat, "N", "S"),
          formatAngle(position.lon, "E", "W"),
          distance < 0.005 ? "–" : String(Math.round(course) % 360).padStart(3, "0") + "°",
          distance.toFixed(2) + " nm",
          formatUtc(model.t0 + point.t * MS_PER_HOUR),
        ].forEach((text) => {
          row.insertCell().textContent = text;
        });
        previous = point;
      });
    }

    const exportButtons = [element("sp-gpx"), element("sp-gpx-opencpn")];

    function setCurrent(value) {
      current = value;
      exportButtons.forEach((button) => {
        button.disabled = value === null;
      });
    }

    function uniqueId() {
      if (root.crypto && root.crypto.randomUUID) return root.crypto.randomUUID();
      return "xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx".replace(/x/g, () => Math.floor(Math.random() * 16).toString(16));
    }

    function download(opencpn) {
      if (current === null) return;
      const name = container.dataset.name + " " + current.result.name;
      const gpx = SearchPattern.toGpx(model, current.vessel, current.result, {
        name: name,
        created: Date.now(),
        opencpn: opencpn,
        guid: uniqueId,
      });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([gpx], { type: "application/gpx+xml" }));
      link.download =
        (name + (opencpn ? " opencpn" : "")).replace(/[^A-Za-z0-9]+/g, "-").replace(/^-|-$/g, "").toLowerCase() + ".gpx";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }

    function update() {
      if (model === null) return;
      planLayer.clearLayers();
      setCurrent(null);
      waypointTable.replaceChildren();
      setMessage(warning, "");
      const values = readInputs();
      const problem = validate(values);
      if (problem !== "") {
        fillSummary(null);
        setMessage(status, problem);
        drawCloud(SearchPattern.endHours(model), null);
        legend.textContent =
          "Red dots: simulated positions at the end of the simulation (" +
          formatUtc(model.t0 + SearchPattern.endHours(model) * MS_PER_HOUR) +
          ")." +
          strandedNote;
        return;
      }
      setMessage(status, "");

      const position = SearchPattern.project(model, values.longitude, values.latitude);
      const vessel = { x: position.x, y: position.y, t: (values.time - model.t0) / MS_PER_HOUR, speed: values.speed };
      const options = { spacing: values.spacing, sweepWidth: values.sweepWidth, containment: values.containment };
      const results = SearchPattern.PATTERNS.map((pattern) => {
        const result = SearchPattern.plan(model, vessel, options, pattern.id);
        result.id = pattern.id;
        result.name = pattern.name;
        return result;
      });
      const selected = results.find((result) => result.id === selectedId);
      fillSummary(results);

      L.circleMarker(toLatLng(vessel), { radius: 7, color: "#1a2e4a", fillColor: "#f1c40f", fillOpacity: 1 })
        .bindTooltip("Vessel")
        .addTo(planLayer);

      const messages = [];
      if (vessel.t < 0) messages.push("The vessel position is from before the start of the simulation.");
      if (!selected.ok) {
        messages.push(selected.reason);
        drawCloud(SearchPattern.endHours(model), null);
        legend.textContent = "Red dots: simulated positions at the end of the simulation." + strandedNote;
      } else {
        drawCloud(selected.tReference, selected);
        const extent = drawPlan(vessel, selected);
        fillWaypoints(vessel, selected);
        setCurrent({ vessel: vessel, result: selected });
        legend.textContent =
          "Red dots: simulated positions at " +
          formatUtc(model.t0 + selected.tReference * MS_PER_HOUR) +
          (selected.area ? " (middle of the search) with the search area." : " (arrival at the drift track).") +
          " Dashed: transit. Blue: search track over ground." +
          strandedNote;
        if (selected.beyondSimulation) {
          messages.push(
            "This pattern needs drift data until " +
              formatUtc(model.t0 + selected.requiredHours * MS_PER_HOUR) +
              ", but the simulation ends at " +
              formatUtc(model.t0 + SearchPattern.endHours(model) * MS_PER_HOUR) +
              ". The drift is assumed to stop there, so the plan is unreliable. Run a simulation with a duration of at least " +
              Math.ceil(selected.requiredHours) +
              " hours.",
          );
        }
        if (!fitted) {
          map.fitBounds(L.latLngBounds(extent.concat(model.tracks.flat().map((c) => [c[1], c[0]]))).pad(0.1));
          fitted = true;
        }
      }
      setMessage(warning, messages.join(" "));
    }

    function fitAll() {
      if (model === null) return;
      const bounds = L.latLngBounds(model.tracks.flat().map((coordinate) => [coordinate[1], coordinate[0]]));
      planLayer.eachLayer((layer) => {
        if (layer.getBounds) bounds.extend(layer.getBounds());
        else if (layer.getLatLng) bounds.extend(layer.getLatLng());
      });
      map.fitBounds(bounds.pad(0.1));
    }

    inputs.time.value = inputTimeValue(Date.now());
    Object.values(inputs).forEach((input) => {
      if (input !== inputs.background) input.addEventListener("input", update);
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
          fitted = false;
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

    fetch(container.dataset.geojsonUrl, { credentials: "same-origin" })
      .then((response) => {
        if (!response.ok) throw new Error("download");
        return response.text();
      })
      .then((text) => {
        let geojson = null;
        try {
          geojson = JSON.parse(text);
        } catch (error) {
          throw new Error("no-times");
        }
        model = SearchPattern.parseGeojson(geojson);
        for (const track of model.tracks) {
          L.polyline(
            track.map((coordinate) => [coordinate[1], coordinate[0]]),
            { color: "#7f8c8d", weight: 1, opacity: 0.5, interactive: false },
          ).addTo(trackLayer);
        }
        fitAll();
        update();
      })
      .catch((error) => {
        const reasons = {
          "no-times":
            "The result of this simulation does not contain time steps. Run the simulation again to plan search patterns.",
          "too-short": "The simulation is too short to plan search patterns.",
        };
        setMessage(status, reasons[error.message] || "The simulation result could not be loaded.");
      });
  }

  document.addEventListener("DOMContentLoaded", () => {
    const container = document.getElementById("search-pattern");
    if (container) initialise(container);
  });
})(typeof window !== "undefined" ? window : globalThis);
