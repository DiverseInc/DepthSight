// @vitest-environment jsdom
// src/__tests__/pwaDynamicSelectionCapability.test.tsx
//
// THE PWA'S CAPABILITY HOOK MUST CARRY THE SERVER'S ANSWER.
//
// The dynamic symbol-selection capability comes from the SAME
// `GET /api/v1/capabilities` document as the oracle's answer, so it travels
// in the SAME hook and the SAME React Query entry: one request, one answer,
// one cache entry.
//
// These tests mount the REAL hook with the PWA's own api service mocked and
// assert that the server's document really arrives, and that a client which
// has NOT heard back yet fails CLOSED.
//
// The PWA has no test runner of its own, so -- like
// `pwaOracleAvailability.test.tsx` -- this test lives in the repository's
// only front-end runner and imports the PWA code across the project
// boundary. That is a test-only dependency; the product code of the frontend
// does not depend on the PWA.

import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { dynamicSelectionIsUsable } from "../../../pwa/lib/dynamicSelectionCapability";
import { useOracleAvailability } from "../../../pwa/lib/useOracleAvailability";

vi.mock("../../../pwa/services/api", () => ({
	api: {
		getCapabilities: vi.fn(),
	},
}));

import { api } from "../../../pwa/services/api";

const getCapabilities = vi.mocked(api.getCapabilities);

/** What the server says RIGHT NOW. Flipped by the tests. */
const serverSays = {
	oracleAvailable: false,
	oracleDefaultConfidence: 95,
	dynamicSymbolSelectionAvailable: false,
};

let queryClient: QueryClient;

/**
 * The PWA mounts a `QueryClientProvider` at its root (`pwa/index.tsx`), so
 * the hook is rendered inside one here too.
 */
function wrapper({ children }: { children: ReactNode }) {
	return (
		<QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
	);
}

beforeEach(() => {
	queryClient = new QueryClient({
		defaultOptions: { queries: { retry: false } },
	});
	serverSays.oracleAvailable = false;
	serverSays.oracleDefaultConfidence = 95;
	serverSays.dynamicSymbolSelectionAvailable = false;
	getCapabilities.mockReset();
	getCapabilities.mockImplementation(async () => ({ ...serverSays }));
});

afterEach(() => {
	cleanup();
});

describe("the PWA's capability hook carries the server's answer", () => {
	it("carries the dynamic-selection capability the server published", async () => {
		serverSays.dynamicSymbolSelectionAvailable = true;

		const { result } = renderHook(() => useOracleAvailability(), { wrapper });

		await waitFor(() => {
			expect(result.current.capability).toBeDefined();
		});

		expect(
			result.current.capability?.dynamicSymbolSelectionAvailable,
		).toBe(true);
		expect(dynamicSelectionIsUsable(result.current.capability)).toBe(true);
	});

	it("carries a NO just as faithfully", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		const { result } = renderHook(() => useOracleAvailability(), { wrapper });

		await waitFor(() => {
			expect(result.current.capability).toBeDefined();
		});

		expect(
			result.current.capability?.dynamicSymbolSelectionAvailable,
		).toBe(false);
		expect(dynamicSelectionIsUsable(result.current.capability)).toBe(false);
	});

	it("fails CLOSED while the server has not answered yet", async () => {
		// A probe that has not answered leaves no capability behind, and a
		// client that shows a mode optimistically is not safe.
		let release: (value: unknown) => void = () => {};
		getCapabilities.mockImplementation(
			() =>
				new Promise((resolve) => {
					release = resolve;
				}),
		);

		const { result } = renderHook(() => useOracleAvailability(), { wrapper });

		await waitFor(() => {
			expect(getCapabilities).toHaveBeenCalled();
		});

		expect(result.current.capability).toBeUndefined();
		expect(dynamicSelectionIsUsable(result.current.capability)).toBe(false);

		await act(async () => {
			release({ ...serverSays });
		});
	});
});
