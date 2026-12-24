self.addEventListener("push", event => {
    let payload = {};
    if (event.data) {
        const text = event.data.text();
        try {
            payload = JSON.parse(text);
            if (!payload || typeof payload !== "object") {
                payload = { body: text };
            }
        } catch {
            payload = { body: text };
        }
    }

    const title = payload.title || "BOSS 重生提醒";
    const options = {
        body: payload.body || "有 BOSS 已到重生時間。",
        icon: "/icons/boss.svg",
        badge: "/icons/boss.svg",
        tag: payload.tag || "boss-respawn",
        data: { url: payload.url || "/" },
        renotify: true
    };

    event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", event => {
    event.notification.close();
    const notificationData = event.notification.data || {};
    const requestedUrl = new URL(notificationData.url || "/", self.location.origin);
    const targetUrl = requestedUrl.origin === self.location.origin
        ? requestedUrl.href
        : self.location.origin;

    event.waitUntil((async () => {
        const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
        for (const client of windows) {
            if (client.url.startsWith(self.location.origin) && "focus" in client) {
                await client.navigate(targetUrl);
                return client.focus();
            }
        }
        return self.clients.openWindow(targetUrl);
    })());
});
