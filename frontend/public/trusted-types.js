// The Trusted Types default policy (blueprint 17.3, R-82.1). The CSP from src/proxy.ts (src/lib/csp.ts) sets
// `require-trusted-types-for 'script'` and allows only this policy. app/layout.tsx loads this file first in <head>,
// before the bundler's runtime needs it.
//
// The bundler's runtime loads code chunks by assigning plain strings to script.src; the browser passes those through
// this policy, which admits same-origin /_next/ URLs and rejects everything else. React's own client-side creation of
// a <script> element is the only HTML string admitted. No createScript: strings are never evaluated as code.
(function () {
  "use strict";
  var tt = window.trustedTypes;
  if (!tt || !tt.createPolicy) return;
  tt.createPolicy("default", {
    createScriptURL: function (input) {
      var url = new URL(input, document.baseURI);
      if (url.origin === window.location.origin && url.pathname.indexOf("/_next/") === 0) return input;
      throw new TypeError("Trusted Types: script URL refused: " + input);
    },
    createHTML: function (input) {
      if (input === "<script></script>") return input;
      throw new TypeError("Trusted Types: HTML string refused");
    },
  });
})();
