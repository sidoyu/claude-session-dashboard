const CACHE_NAME = 'claude-dashboard-2b4b633245';

// 앱 껍데기만 캐시한다. 세션 페이지·검색 결과·API 응답은 항상 서버에서 받는다
// (서버는 옛 형식 세션 페이지를 내주지 않는데, 캐시 사본에는 그 확인이 닿지 않는다).
const SHELL = ['/', '/index.html', '/search.html', '/icon.png'];

self.addEventListener('install', function() {
  self.skipWaiting();
});

self.addEventListener('fetch', function(event) {
  const url = new URL(event.request.url);
  // 질의 문자열이 붙은 요청(search.html?q=…)은 캐시하지 않는다 — 검색어가 브라우저에 남지 않게.
  if (event.request.method !== 'GET' || url.origin !== self.location.origin ||
      url.search || SHELL.indexOf(url.pathname) < 0) {
    return;
  }

  // 캐시 우선, 백그라운드에서 업데이트
  event.respondWith(
    caches.open(CACHE_NAME).then(function(cache) {
      return cache.match(event.request).then(function(cached) {
        var fetched = fetch(event.request).then(function(response) {
          if (response.ok) {
            cache.put(event.request, response.clone());
          }
          return response;
        }).catch(function() {
          return cached;
        });

        return cached || fetched;
      });
    })
  );
});

// 새 SW 활성화 시 이 대시보드의 캐시를 이름과 관계없이 모두 지우고(같은 출처의 다른 앱 캐시는
// 두고 · 설치 때 미리 채우는 것이 없어 지울 손해가 없다 · 옛 SW 가 같은 이름으로 담아 둔 세션 페이지
// 사본까지 없앤다) 열려 있는 페이지도 바로 새 SW 가 맡는다.
self.addEventListener('activate', function(event) {
  event.waitUntil(
    caches.keys().then(function(names) {
      return Promise.all(
        names.filter(function(n) { return n.indexOf('claude-dashboard-') === 0; })
          .map(function(n) { return caches.delete(n); })
      );
    }).then(function() {
      return self.clients.claim();
    })
  );
});
