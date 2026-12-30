[![GitHub Workflow Status](https://github.com/digitalfabrik/opendrift-leeway-webgui/workflows/Tests/badge.svg)](https://github.com/digitalfabrik/opendrift-leeway-webgui/actions?query=workflow%3ATests)
[![Pylint](https://img.shields.io/badge/pylint-10.00-brightgreen)](https://www.pylint.org/)
[![PyPi](https://img.shields.io/pypi/v/opendrift-leeway-webgui.svg)](https://pypi.org/project/opendrift-leeway-webgui/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

# About

This projects provides a web service for [OpenDrift](https://github.com/OpenDrift/opendrift) [Leeway](https://opendrift.github.io/choosing_a_model.html) simulations. The goal is to support Search and Rescue operations with drift simulations of persons in water and boats based on sea currents and wind. Simulations can be managed with a web interface or REST API. E-mail can be used to start simulations and receive the result in low bandwidth environments. It is also possible to integrate the service into other tools via the API and webhooks for finished simulations. The results are provided as images (map) and GeoJSON (particle drift trajectories). Additionally, search patterns can be planned based on SAR vessel speed and position, in the web interface or via the API (including GPX routes for chart plotters).

It is possible to use the service at [leeway.tuerantuer.org](https://leeway.tuerantuer.org).

Sample output from the leeway tool (100 points, 1km radius, south of Lampedusa):

![Example leeway output](./.github/leeway-simulation-output.png)

# Usage

Django users have to be created in the CRUD backend, available at https://leeway.example.com/admin. E-mail addresses should be added for users as they receive the result via e-mail.

The program regularly fetches incoming mails via IMAP and starts simulations from key-value-pairs in the mail subject or text body. The sender of the mail needs to have an associated account. Allowed keys via e-mail are: `longitude`, `latitude`, `object_type`, `radius`, `duration`, `start_time`. The separator between key and value is `=`. Key-value-pairs are separated by `;` in the subject and by new lines in the text body. The date format for start date is `YYYY-MM-DD HH:MM:SS`.

## Login with Keycloak (OpenID Connect)

In addition to the local login, users can log in via an OpenID Connect provider like [Keycloak](https://www.keycloak.org/). The login is enabled as soon as a client ID is configured:

1. Create a confidential OpenID Connect client in your Keycloak realm (client authentication enabled, standard flow) and add `https://leeway.example.com/oidc/callback/` as valid redirect URI.
2. Add the client to the config file `/etc/opendrift-leeway-webgui.ini`:
   ```dosini
   [oidc]
   OIDC_CLIENT_ID = <your-client-id>
   OIDC_CLIENT_SECRET = <your-client-secret>
   OIDC_ISSUER = https://keycloak.example.com/realms/<your-realm>
   ```

Users are matched to existing accounts by their e-mail address. Unknown users are created on their first login, set `OIDC_CREATE_USER = False` to only allow existing accounts. The endpoints are derived from the issuer URL and can be overridden with `OIDC_AUTH_ENDPOINT`, `OIDC_TOKEN_ENDPOINT`, `OIDC_USER_ENDPOINT` and `OIDC_JWKS_ENDPOINT` for other providers.

# API usage

API documentation can be found at: https://leeway.tuerantuer.org/api/docs/

Authentication can be provided in three ways:
1. Via your session cookie, obtained from the normal login
2. Via an authentication token, can be obtained via [/api/v1/auth/login/](https://leeway.tuerantuer.org/api/v1/docs/#/auth/auth_login_create) using HTTP Basic authentication:
   ```bash
   curl -X POST -u username:password https://leeway.tuerantuer.org/api/v1/auth/login/
   ```
   Send the returned token in the header `Authorization: Token <token>` with subsequent requests.
3. Via an access token without expiration date, generated in the web interface under *Access Tokens* in the user menu. It is sent in the same `Authorization: Token <token>` header and is valid for all API endpoints until it is revoked.

## Search patterns

Search patterns for a finished simulation are planned with the position, time and speed of the search vessel:

```bash
curl -H "Authorization: Token <token>" \
  "https://leeway.tuerantuer.org/api/v1/simulations/<uuid>/search-patterns/?latitude=33.8&longitude=11.1&time=2026-12-01T08:00:00Z&speed=10&spacing=1"
```

The response contains all patterns (expanding square, sector, parallel sweep, creeping line and track line) with their waypoints over ground, times, track length and the share of simulated positions swept. A single pattern can be downloaded as GPX route from `/api/v1/simulations/<uuid>/search-patterns/<pattern>/gpx/` with the same parameters (add `opencpn=true` for the OpenCPN extensions). The simulated positions at a point in time are available at `/api/v1/simulations/<uuid>/particles/?time=...`, those at all time steps of the simulation at `/api/v1/simulations/<uuid>/drift/`. The web interface uses the same endpoints, so both always show the same patterns.

# Installation

**Prerequisite:** _Python 3.13 or later is required._

1. Clone this repository and change into the new directory:
   ```bash
   git clone git@github.com:digitalfabrik/opendrift-leeway-webgui.git leeway
   cd leeway
   ```
2. Create a virtual environment outside of the project directory and activate it:
   ```bash
   python3 -m venv ~/.venv
   source ~/.venv/bin/activate
   ```
3. Install the dependencies:
   ```bash
   pip install -e .[dev]
   ```
4. Create minimal config file `/etc/opendrift-leeway-webgui.ini` to enable `DEBUG` mode:
   ```dosini
   [base]
   DEBUG = True
   ```
5. Initialize the database:
   ```bash
   cd opendrift_leeway_webgui
   python3 manage.py migrate
   python3 manage.py createsuperuser
   ```
6. Build the enhanced Docker container:
   ```bash
   cd opendrift
   docker build -t opendrift-leeway-custom .
   ```

# Development Server

1. Switch into the cloned project and then into the `opendrift_leeway_webgui` subdirectory.
2. Open two terminals:
   1. In the first terminal run:
      ```bash
      source ../.venv/bin/activate
      python3 manage.py runserver
      ```
   2. In the second terminal run:
      ```bash
      source ../.venv/bin/activate
      celery -A leeway worker -l INFO
      ```


# Releasing

Run `bumpver update` to perform the following tasks with one command:

1. Bump the version in `pyproject.toml`
2. Create a version bump commit
3. Create a new version tag
4. Push the commit and tag
5. Create a new release on PyPI via GitHub Actions


# Production Server

This details the installation on Debian with Apache2 and mod_wsgi.

1. Create target directory on the production system:
   ```bash
   sudo mkdir /opt/iopendrift-leeway-webgui
   sudo chown www-data:www-data /opt/opendrift-leeway-webgui
   ```
2. Create the virtual environment:
   ```bash
   sudo -u www-data bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```
3. Install the application into the virtual environment:
   ```bash
   pip install opendrift-leeway-webgui
   ```
4. Copy the example config file to `/etc/opendrift-leeway-webgui.ini` and fill in the template
5. Install Docker and add the `docker` group to the `www-data` user.
6. Create symlink to facilitate the Apache configuration:
   ```bash
   ln -s $(python -c "from opendrift_leeway_webgui.core import wsgi; print(wsgi.__file__)") .
   ```
7. Configure Apache2 according to the example.
8. Set up Celery worker with `leeway-celery.service` and start the service.
