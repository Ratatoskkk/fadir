// The trend filters behind the Ticker view's indicator panes, written to match the
// EasyLanguage cases they come from:
//
//   Case 50  Average(Close, N1*5) - Average(Close, N1*5)[1]  vs  N2*5
//   Case 51  VHF(N1*5, High, Low, Close)                    vs  N2*5
//   Case 52  ADX(25)                                         vs  N2*5
//
// Long when the left side is above N2*5, short when below. Every series is the length
// of its input, with null wherever the lookback is not yet filled.

export function sma(values, length) {
  const out = new Array(values.length).fill(null);
  let sum = 0;
  for (let i = 0; i < values.length; i++) {
    sum += values[i];
    if (i >= length) sum -= values[i - length];
    if (i >= length - 1) out[i] = sum / length;
  }
  return out;
}

/** The local date six days after `day` (YYYY-MM-DD): the last day of a weekly bar's week. */
const weekEnd = (day) => new Date(Date.parse(`${day}T00:00:00Z`) + 6 * 86400000).toISOString().slice(0, 10);

/**
 * A moving average of `length` trading days at each bar, whatever the bars' interval, as
 * an N-day average is read everywhere: the mean of the last N daily closes. `days` and
 * `closes` are the daily closes by local date (YYYY-MM-DD), oldest first; each bar has its
 * local `day`. A daily bar reads the average through its own day, a weekly bar through
 * its week's last trading day. An intraday bar reads it as of the last close before it:
 * the previous session's, or its own session's once that has closed (after hours), so a
 * day never borrows a close it has not reached.
 */
export function dailyAverage(bars, interval, days, closes, length) {
  const sums = [0];
  for (const c of closes) sums.push(sums[sums.length - 1] + c);
  // How many daily closes fall on or before (or strictly before) a date.
  const count = (day, inclusive) => {
    let lo = 0, hi = days.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (days[mid] < day || (inclusive && days[mid] === day)) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };
  const intraday = /[mh]$/.test(interval);
  return bars.map((bar) => {
    if (!bar.day) return null;
    const end = interval === "1wk"
      ? count(weekEnd(bar.day), true)
      : count(bar.day, !intraday || bar.extended === "post");
    return end >= length ? (sums[end] - sums[end - length]) / length : null;
  });
}

/** Case 50: one-bar change of the simple moving average. */
export function maSlope(close, length) {
  const avg = sma(close, length);
  return avg.map((v, i) => (v === null || i === 0 || avg[i - 1] === null ? null : v - avg[i - 1]));
}

/**
 * Case 51: Vertical Horizontal Filter. Range of the window (highest high less lowest
 * low, since the call passes High and Low) over the sum of absolute close-to-close moves.
 */
export function vhf(high, low, close, length) {
  const out = new Array(close.length).fill(null);
  for (let i = length; i < close.length; i++) {
    let hi = -Infinity, lo = Infinity, path = 0;
    for (let j = i - length + 1; j <= i; j++) {
      if (high[j] > hi) hi = high[j];
      if (low[j] < lo) lo = low[j];
      path += Math.abs(close[j] - close[j - 1]);
    }
    out[i] = path > 0 ? (hi - lo) / path : null;
  }
  return out;
}

/** Case 52: Wilder's ADX. The first value lands at bar 2·length − 1. */
export function adx(high, low, close, length) {
  const n = close.length;
  const out = new Array(n).fill(null);
  if (n <= 2 * length) return out;
  let tr = 0, plus = 0, minus = 0, dxSum = 0, value = null;
  for (let i = 1; i < n; i++) {
    const up = high[i] - high[i - 1];
    const down = low[i - 1] - low[i];
    const range = Math.max(high[i] - low[i], Math.abs(high[i] - close[i - 1]), Math.abs(low[i] - close[i - 1]));
    const pdm = up > down && up > 0 ? up : 0;
    const mdm = down > up && down > 0 ? down : 0;
    if (i <= length) {
      tr += range; plus += pdm; minus += mdm;
      if (i < length) continue;
    } else {
      tr += range - tr / length;
      plus += pdm - plus / length;
      minus += mdm - minus / length;
    }
    const pdi = tr > 0 ? (100 * plus) / tr : 0;
    const mdi = tr > 0 ? (100 * minus) / tr : 0;
    const dx = pdi + mdi > 0 ? (100 * Math.abs(pdi - mdi)) / (pdi + mdi) : 0;
    if (value === null) {
      dxSum += dx;
      if (i === 2 * length - 1) { value = dxSum / length; out[i] = value; }
    } else {
      value = (value * (length - 1) + dx) / length;
      out[i] = value;
    }
  }
  return out;
}

export const ADX_LENGTH = 25;

/**
 * Each bar's volume split into buying and selling. Yahoo does not say which side started
 * a trade, so a bar's buying share is where its close sits between its low and high (the
 * close location used by Accumulation/Distribution); a bar with no range counts as
 * buying if it closed above the bar before, selling if below, half each if level.
 */
export function volumeSplit(bars) {
  const buy = new Array(bars.close.length).fill(0);
  const sell = new Array(bars.close.length).fill(0);
  for (let i = 0; i < bars.close.length; i++) {
    const v = bars.volume[i] || 0;
    const range = bars.high[i] - bars.low[i];
    const prev = i > 0 ? bars.close[i - 1] : bars.close[i];
    const share = range > 0
      ? (bars.close[i] - bars.low[i]) / range
      : bars.close[i] > prev ? 1 : bars.close[i] < prev ? 0 : 0.5;
    buy[i] = v * share;
    sell[i] = v - buy[i];
  }
  return { buy, sell };
}

export const FILTERS = [
  {
    key: "maSlope",
    label: "ticker.maSlope",
    usesN1: true,
    defaults: { n1: 4, n2: 0 },
    compute: (bars, n1) => maSlope(bars.close, n1 * 5),
    period: (n1) => n1 * 5,
  },
  {
    key: "vhf",
    label: "ticker.vhf",
    usesN1: true,
    defaults: { n1: 6, n2: 0.07 },
    compute: (bars, n1) => vhf(bars.high, bars.low, bars.close, n1 * 5),
    period: (n1) => n1 * 5,
  },
  {
    key: "adx",
    label: "ticker.adx",
    usesN1: false,
    defaults: { n1: 5, n2: 5 },
    compute: (bars) => adx(bars.high, bars.low, bars.close, ADX_LENGTH),
    period: () => ADX_LENGTH,
  },
];

/** "long" above the level, "short" below it, "flat" on it, or null before it is defined. */
export function filterState(value, level) {
  if (value === null || value === undefined) return null;
  if (value > level) return "long";
  if (value < level) return "short";
  return "flat";
}
