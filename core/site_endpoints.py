"""Prefer the optimized mirrors and retry safe reads on their known fallback."""

from urllib.parse import urlsplit, urlunsplit

import requests


SITE_HOSTS = {
    "square": ("api.sqface.sbs", "api.squarefaceicon.org"),
    "aihub": ("aihub.dog", "aihub.top"),
}


class PreferredSiteSession(requests.Session):
    def __init__(self, site):
        super().__init__()
        self.site_hosts = SITE_HOSTS[site]
        self.active_host = self.site_hosts[0]

    def request(self, method, url, **kwargs):
        response_validator = kwargs.pop("response_validator", None)
        parts = urlsplit(url)
        safe = method.upper() in ("GET", "HEAD") or parts.path.endswith("/auth/login")
        if parts.hostname not in self.site_hosts:
            return super().request(method, url, **kwargs)
        if not safe:
            target = urlunsplit((parts.scheme, self.active_host, parts.path, parts.query, parts.fragment))
            return super().request(method, target, **kwargs)
        for index, host in enumerate(self.site_hosts):
            target = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
            try:
                response = super().request(method, target, **kwargs)
            except (requests.ConnectionError, requests.Timeout):
                if index == len(self.site_hosts) - 1:
                    raise
                continue
            unavailable = response.status_code >= 500 or response.status_code in (404, 408)
            invalid_data = (response.status_code == 200 and response_validator is not None
                            and not response_validator(response))
            if invalid_data:
                response.close()
                if index == len(self.site_hosts) - 1:
                    raise requests.RequestException("Site returned incomplete data")
                continue
            if not unavailable or index == len(self.site_hosts) - 1:
                if not unavailable:
                    self.active_host = host
                return response
            response.close()
        raise requests.ConnectionError("Both configured sites are unavailable")
