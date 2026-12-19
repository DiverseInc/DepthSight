/**
 * Formatting for the admin platform-health metrics.
 *
 * The API publishes a metric as `null` when the platform does not collect
 * it. A null is NOT zero and NOT a reading: the console has to say that it
 * does not know, rather than render a number nobody measured. That is the
 * whole reason the metric is nullable -- the endpoint used to publish four
 * hardcoded constants (22.0 ms, 99.98%, 1,234,567 requests, 0.02% errors)
 * that the dashboard showed as if they were measurements of the live
 * system.
 */

export const UNMEASURED_LABEL = "Not measured";

/** Render a metric value, or say plainly that it was not measured. */
export function formatSystemMetric(
	value: number | null | undefined,
	format: (measured: number) => string,
	suffix = "",
): string {
	if (value === null || value === undefined) return UNMEASURED_LABEL;
	return `${format(value)}${suffix}`;
}

/**
 * The colour class for a metric's verdict.
 *
 * An unmeasured metric gets NO verdict at all: a green "uptime" badge for a
 * number nobody measured is exactly the lie this change removes.
 */
export function systemMetricVerdictClass(
	value: number | null | undefined,
	verdict: (measured: number) => string,
): string {
	if (value === null || value === undefined) return "";
	return verdict(value);
}
