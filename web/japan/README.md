# Browser region defaults

The browser worker reads its time zone from the systemd drop-in `70-browser-country.conf` on `avenlurio-browser@1.service`. Use `Europe/Berlin` in Frankfurt, `Europe/London` in London and `Asia/Tokyo` in Tokyo. Only Tokyo uses [the Japan settings](70-japan.conf), including `AVENLURIO_REGION=JP`. Host time, scheduled jobs and database settings stay independent.

On a new browser launch, [the session manager](../chrome_session.py) keeps the selected interface language and sets Japanese regional preferences for web content. [Declarative rules](extension/region.json) apply to direct navigation and quick links. They set the region on supported YouTube and Google Search pages and centre blank Google Maps launches on Tokyo. Explicit regions and map destinations take precedence. Sites may still use IP geolocation or account settings.

For recovery, install the signed CRX and matching registration from the recovery bundle. [The build script](build.sh) is for packaging an updated extension on the Japan host. Preserve the existing signing key there for the same extension ID. Keep it out of the repository. Apply changes while the worker is idle. Verify the resulting browser time zone with `Intl.DateTimeFormat().resolvedOptions().timeZone` in a fresh session and check the YouTube region and blank Maps launch.
