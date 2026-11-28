// Minimal service worker - exists only to satisfy PWA installability
// criteria. Deliberately does no caching: search results and account state
// are live and per-request, so caching a response risks serving stale
// results later. Every request just passes straight through to the network.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (event) => {
  event.respondWith(fetch(event.request));
});
