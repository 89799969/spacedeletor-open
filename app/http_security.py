"""Loopback authority gate shared by the user, desktop and demo services."""
from starlette.middleware.trustedhost import TrustedHostMiddleware


class LoopbackHostMiddleware(TrustedHostMiddleware):
    def __init__(self, app):
        super().__init__(app, allowed_hosts=['127.0.0.1', 'localhost'], www_redirect=False)

    async def __call__(self, scope, receive, send):
        if scope['type'] in {'http', 'websocket'}:
            # Hostnames are case-insensitive. Starlette 1.7.0 preserves their
            # case when parsing, so normalize only this header in a copied scope.
            scope = {**scope, 'headers': [(key, value.lower() if key == b'host' else value)
                                         for key, value in scope['headers']]}
        await super().__call__(scope, receive, send)
