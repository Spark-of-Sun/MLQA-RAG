"use client";

import { createContext, useContext, type ReactNode } from "react";

// Whether error messages may show the debugging fields (status, code, endpoint, request id). The root layout
// resolves FRONTEND_VERBOSE_ERRORS on the server (lib/verbose-errors.ts) and passes only this boolean down; no other
// setting reaches the browser. Off outside the provider.
const VerboseErrorsContext = createContext(false);

export function VerboseErrorsProvider({ verbose, children }: { verbose: boolean; children: ReactNode }) {
  return <VerboseErrorsContext.Provider value={verbose}>{children}</VerboseErrorsContext.Provider>;
}

export function useVerboseErrors(): boolean {
  return useContext(VerboseErrorsContext);
}
