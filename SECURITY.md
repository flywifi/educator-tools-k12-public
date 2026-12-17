<!-- last_reviewed: 2026-12-17 | owner: security-maintainer -->
# Security policy

## Reporting a vulnerability
Please report it privately: on this repository's **Security** tab, open **Advisories** and choose
**Report a vulnerability**. Don't put the details in a public issue. If that button is missing, open
an issue that says only that you have a security report and asks for a private channel.

Include what you found, how to reproduce it, and which file or tool is affected. The reply comes in
the report's private thread.

## What is in scope
- The tools in `tools/` and `shared/`, including the local tool server (`tools/mcp_server.py`) and
  the optional hosted server (`tools/mcp_http_server.py`, `deploy/mcp/`).
- The release files attached to GitHub Releases.
- Anything that could expose student information. TOS is built to never hold real student data
  (`shared/students/student-data-policy.md`); a way around that is a security issue.

## Supported versions
Only the newest release gets fixes.

Details of the project's own security review: `security/SECURITY_REVIEW.md`.
