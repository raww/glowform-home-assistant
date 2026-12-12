# Changelog

## 0.4.1
- Version bump so HACS offers a fresh download. If setup failed with "No module named custom_components.glowform.switch", the earlier download was incomplete: redownload in HACS and restart.

## 0.4.0
- Glowform is now a Home Assistant integration (install with HACS), replacing the Glowform Hub add-on.
  It runs on Home Assistant's own address and sign-in: no port, no hub key, nothing to discover.
- Glowform panel in the sidebar, `switch.glowform_show` and `select.glowform_saved_show`.
- Plays pixel controllers over sACN (E1.31), Art-Net and DDP.
- Keeps up to 12 saved shows, one per room and effect.
- Twinkly sets are checked every second, so a show comes back fast when another app signs in to the light.
- A pixel controller that can't be found yet (still booting, or a .local name) is tried again every 20 s.
- Stopping a show ends each pixel controller on a dark frame, so it doesn't hold the last look.
