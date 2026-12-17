"use strict";

const TITLE = "Steward";
const ICON = "/static/icon-192.png";

function pagePath(url) {
  return typeof url === "string" && url.startsWith("/") && !url.startsWith("//") ? url : "/";
}

function message(event) {
  try {
    return (event.data && event.data.json()) || {};
  } catch {
    return {};
  }
}

async function openPage(path) {
  const url = new URL(path, self.location.origin).href;
  const pages = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  for (const page of pages) {
    try {
      const shown = await page.navigate(url);
      if (shown) {
        return shown.focus();
      }
    } catch {
      /* A page this worker does not control refuses navigate; the next one or a new window takes it. */
    }
  }
  return self.clients.openWindow(url);
}

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  const shown = message(event);
  event.waitUntil(
    self.registration.showNotification(typeof shown.title === "string" ? shown.title : TITLE, {
      body: typeof shown.body === "string" ? shown.body : "",
      icon: ICON,
      data: { path: pagePath(shown.url) },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(openPage(pagePath(event.notification.data && event.notification.data.path)));
});
