"""The SSRF resolve-validate-pin transport (design §5, D8; F-03).

https only, userinfo and non-443 ports rejected, IDNA-normalized host,
registered-host pinning in both modes, ``getaddrinfo`` with **all**
resolved IPs validated (private/loopback/link-local incl.
169.254.169.254/reserved/multicast/unspecified plus the explicit deny
prefix ``2002::/16``), socket connect to the validated IP with
``server_hostname`` (SNI + Host preserved), no connection reuse across
validations, redirects never followed. Save-time validation runs steps
1–4 without a request.
"""
