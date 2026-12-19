// src/__tests__/aiChatErrorReferenceId.test.ts
//
// Every 5xx response now carries a generated `error_id` in the body and a
// generic message telling the user to quote it to support. The AI chat widget
// renders `Error: ${error.message}`, so apiClient must surface that id when
// the parsed body actually has one -- and leave every other error message
// byte-for-byte unchanged (older 5xx bodies, 4xx/422, network failures).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "@/lib/apiClient";

const ERROR_ID = "3f2a9c4b5d6e7f8091a2b3c4d5e6f701";
const GENERIC_DETAIL =
	"An unexpected error occurred. Quote the reference id when you contact support.";

const jsonResponse = (status: number, body: unknown) =>
	({
		ok: status >= 200 && status < 300,
		status,
		json: async () => body,
	}) as Response;

const postChatError = async (): Promise<string> => {
	try {
		await apiClient("/ai/chat", { method: "POST", body: JSON.stringify({}) });
	} catch (error) {
		return (error as Error).message;
	}
	throw new Error("expected the chat POST to reject");
};

describe("AI chat error reference id", () => {
	beforeEach(() => {
		vi.stubGlobal("localStorage", {
			getItem: () => "test-token",
			setItem: () => {},
			removeItem: () => {},
			clear: () => {},
		});
	});

	afterEach(() => {
		vi.unstubAllGlobals();
	});

	it("includes the reference id when the 5xx body contains error_id", async () => {
		vi.stubGlobal(
			"fetch",
			vi.fn(async () =>
				jsonResponse(500, {
					error: "Internal Server Error",
					detail: GENERIC_DETAIL,
					error_id: ERROR_ID,
				}),
			),
		);

		expect(await postChatError()).toBe(
			`${GENERIC_DETAIL}\n\nReference: ${ERROR_ID}`,
		);
	});

	it("leaves the message unchanged when the body has no error_id", async () => {
		vi.stubGlobal(
			"fetch",
			vi.fn(async () =>
				jsonResponse(500, {
					error: "Internal Server Error",
					detail: GENERIC_DETAIL,
				}),
			),
		);

		expect(await postChatError()).toBe(GENERIC_DETAIL);
	});

	it("never shows an empty or non-string reference", async () => {
		for (const errorId of ["", "   ", null, 123]) {
			vi.stubGlobal(
				"fetch",
				vi.fn(async () =>
					jsonResponse(500, {
						error: "Internal Server Error",
						detail: GENERIC_DETAIL,
						error_id: errorId,
					}),
				),
			);

			expect(await postChatError()).toBe(GENERIC_DETAIL);
		}
	});

	it("leaves 4xx error messages unchanged", async () => {
		vi.stubGlobal(
			"fetch",
			vi.fn(async () =>
				jsonResponse(400, { error: "Bad request", detail: null }),
			),
		);

		expect(await postChatError()).toBe("Bad request");
	});

	it("leaves network failures unchanged", async () => {
		vi.stubGlobal(
			"fetch",
			vi.fn(async () => {
				throw new Error("Network down");
			}),
		);

		expect(await postChatError()).toBe("Network down");
	});
});
