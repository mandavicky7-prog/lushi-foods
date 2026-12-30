/* Service worker Lushi Foods - notifications de commande uniquement.
 * - Ne met en cache AUCUNE page privée/personnelle.
 * - Portée : / (déclarée aussi par l'en-tête Service-Worker-Allowed).
 */
self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', function (event) {
  var data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = { body: event.data ? event.data.text() : 'Nouvelle commande' };
  }
  var title = data.title || 'Nouvelle commande';
  var options = {
    body: data.body || 'Ouvrez votre espace pour voir la commande.',
    tag: data.tag || ('lushi-' + Date.now()),
    renotify: false,
    vibrate: [120, 60, 120],
    data: { url: data.url || '/owner' },
    icon: '/static/icon-192.png',
    badge: '/static/icon-192.png'
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var target = (event.notification.data && event.notification.data.url) || '/owner';
  // Sécurité : n'ouvrir que des chemins locaux.
  if (typeof target !== 'string' || target.charAt(0) !== '/') {
    target = '/owner';
  }
  var absolute = new URL(target, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (clients) {
      for (var i = 0; i < clients.length; i++) {
        var client = clients[i];
        if (client.url && client.url.indexOf(self.location.origin) === 0 && 'focus' in client) {
          if ('navigate' in client) {
            return client.navigate(absolute).then(function (c) { return c.focus(); });
          }
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(absolute);
      }
    })
  );
});
