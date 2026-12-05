"""Локальная 404 для неполных ссылок: не требует панели и не раскрывает токен."""

from __future__ import annotations

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

_NOT_FOUND_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Страница не найдена</title>
  <link rel="stylesheet" href="/statics/subscription/styles/fonts.css">
  <link rel="stylesheet" href="/statics/subscription/styles/variables.css">
  <link rel="stylesheet" href="/statics/subscription/styles/components.css">
  <link rel="stylesheet" href="/statics/subscription/styles/index.css">
  <link rel="icon" href="data:,">
</head>
<body>
  <div class="error-page"><div class="error-content">
    <div class="error-code">404</div>
    <h1 class="error-title" style="margin-top:0.5rem;margin-bottom:12px">Что-то пошло не так</h1>
    <p style="font-family:var(--font-family);font-size:16px;line-height:140%;color:var(--text-secondary);max-width:520px">
      Проверьте, что ссылка полная, или обратитесь в сервис, где оформили подписку
    </p>
  </div></div>
</body>
</html>"""


def local_not_found(request: Request) -> Response:
    """Как в панели: браузеру HTML, VPN-клиентам и API — пустой 404."""
    if "text/html" not in request.headers.get("accept", ""):
        return Response(status_code=404)
    return HTMLResponse(
        content=b"" if request.method == "HEAD" else _NOT_FOUND_HTML,
        status_code=404,
    )
