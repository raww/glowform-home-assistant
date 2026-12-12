# Changelog

## 0.4.1
- Published as a GitHub release with one zip, so HACS installs every file at once. A partial download could leave out `switch.py`, and then Glowform failed to set up with "No module named custom_components.glowform.switch".

## 0.4.0
- Glowform is now a Home Assistant integration (install with HACS), replacing the Glowform Hub add-on.
  It runs on Home Assistant's own address and sign-in: no port, no hub key, nothing to discover.
- Glowform panel in the sidebar, `switch.glowform_show` and `select.glowform_saved_show`.
- Plays pixel controllers over sACN (E1.31), Art-Net and DDP.
- Keeps up to 12 saved shows, one per room and effect.
- Twinkly sets are checked every second, so a show comes back fast when another app signs in to the light.
- A pixel controller that can't be found yet (still booting, or a .local name) is tried again every 20 s.
- Stopping a show ends each pixel controller on a dark frame, so it doesn't hold the last look.
