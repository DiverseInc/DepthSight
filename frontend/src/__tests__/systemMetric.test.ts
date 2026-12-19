// src/__tests__/systemMetric.test.ts
//
// The admin platform-health endpoint used to publish four hardcoded
// constants (22.0 ms, 99.98%, 1,234,567 requests, 0.02% errors) that the
// dashboard rendered as if they were readings of the live system. The
// endpoint now publishes `null` for every metric it does not measure.
//
// The dashboard therefore has to say "Not measured" rather than format a
// number nobody took -- and an unmeasured metric must get NO verdict
// colour at all, because a green "uptime" badge for a number nobody
// measured is the exact lie this change removes.

import { describe, expect, it } from "vitest";
import {
	formatSystemMetric,
	systemMetricVerdictClass,
	UNMEASURED_LABEL,
} from "@/lib/systemMetric";

describe("formatSystemMetric", () => {
	it("renders a measured value with its suffix", () => {
		expect(
			formatSystemMetric(99.98, (measured) => measured.toFixed(2), "%"),
		).toBe("99.98%");
		expect(
			formatSystemMetric(1234, (measured) => measured.toLocaleString()),
		).toBe("1,234");
	});

	it("renders an unmeasured metric as unknown, never as a number", () => {
		expect(formatSystemMetric(null, (measured) => measured.toFixed(2), "%")).toBe(
			UNMEASURED_LABEL,
		);
		expect(formatSystemMetric(undefined, (measured) => measured.toFixed(2))).toBe(
			UNMEASURED_LABEL,
		);
	});

	it("never renders an unmeasured metric as zero", () => {
		expect(formatSystemMetric(null, (measured) => measured.toFixed(2), "%")).not.toBe(
			"0.00%",
		);
	});
});

describe("systemMetricVerdictClass", () => {
	const verdict = (measured: number) =>
		measured >= 99 ? "text-emerald-600" : "text-amber-600";

	it("gives a measured metric its verdict", () => {
		expect(systemMetricVerdictClass(99.5, verdict)).toBe("text-emerald-600");
	});

	it("gives an unmeasured metric NO verdict at all", () => {
		// Not green, not amber, not red: there is nothing to judge.
		expect(systemMetricVerdictClass(null, verdict)).toBe("");
		expect(systemMetricVerdictClass(undefined, verdict)).toBe("");
	});
});
