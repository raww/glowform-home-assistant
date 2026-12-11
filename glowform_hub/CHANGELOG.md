# Changelog

## 0.2.1
- Start under `with-contenv` so the hub gets its Supervisor token: it now publishes
  `sensor.glowform_hub` and can drive Home Assistant lamps.

## 0.2.0
- Rebuilt as the Glowform Hub. Plays the loops the Glowform app renders for each light, from one
  clock, on Twinkly (real-time UDP, re-logs in when another app takes the token), WLED (DDP) and
  Home Assistant lamps. Resumes after restarts. Publishes `sensor.glowform_hub`.
- Requests need a Home Assistant access token, except from the Home Assistant machine itself.
