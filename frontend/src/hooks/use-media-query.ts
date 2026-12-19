// src/hooks/use-media-query.ts

import * as React from "react";

export function useMediaQuery(query: string) {
	// useSyncExternalStore subscribes to the media query directly, so the
	// matching value is available on the first render instead of after an
	// effect has already painted it.
	const subscribe = React.useCallback(
		(onStoreChange: () => void) => {
			const result = window.matchMedia(query);
			result.addEventListener("change", onStoreChange);
			return () => result.removeEventListener("change", onStoreChange);
		},
		[query],
	);

	const getSnapshot = React.useCallback(
		() => window.matchMedia(query).matches,
		[query],
	);

	return React.useSyncExternalStore(subscribe, getSnapshot);
}
