/**
 * SIMX: the simulated instrument drawn in the landing hero. Prices come from a random walk with a slight upward
 * drift, calm and busier stretches, and occasional 1–3% pullbacks, so the line moves up AND down like a real chart.
 */

/** Previous close of SIMX: the dashed reference line, and the base for the day's change. */
export const SIMX_PREV_CLOSE = 1280;

/** Small deterministic PRNG (mulberry32), so the first history is identical on server and client. */
function rng(seed: number) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** Standard normal sample (Box-Muller). */
function gauss(rand: () => number): number {
  const u = Math.max(rand(), 1e-9);
  return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * rand());
}

export interface SimxWalk {
  /** Next price, one step after the previous one. */
  next: () => number;
}

/**
 * Random walk generator. Each step: price × (1 + drift + volatility × noise), where
 * - drift is slightly positive (the line rises over a session),
 * - volatility switches between calm and busy regimes now and then,
 * - a pullback occasionally adds a steady decline of 1–3% spread over a dozen or so steps.
 */
export function createSimxWalk(start = SIMX_PREV_CLOSE * 0.988, seed = 11): SimxWalk {
  const rand = rng(seed);
  const CALM = 0.0007;
  const BUSY = 0.0018;
  const DRIFT = 0.00032;
  let price = start;
  let vol = CALM;
  let pullbackLeft = 0;
  let pullbackStep = 0;

  return {
    next() {
      // Regime switch: calm stretches last longer than busy ones.
      if (vol === CALM ? rand() < 0.02 : rand() < 0.06) vol = vol === CALM ? BUSY : CALM;
      // Start a 1–3% pullback over 8–20 steps.
      if (pullbackLeft === 0 && rand() < 0.008) {
        pullbackLeft = 8 + Math.floor(rand() * 13);
        pullbackStep = (0.01 + rand() * 0.02) / pullbackLeft;
      }
      let move = DRIFT + vol * gauss(rand);
      if (pullbackLeft > 0) {
        move -= pullbackStep;
        pullbackLeft -= 1;
      }
      price = Math.max(1, price * (1 + move));
      return price;
    },
  };
}

/** The first `count` prices of a walk. */
export function simxHistory(walk: SimxWalk, count: number): number[] {
  return Array.from({ length: count }, () => walk.next());
}

/** Percent change against the previous close. */
export const simxChangePct = (price: number): number => (price / SIMX_PREV_CLOSE - 1) * 100;
