# Glowform Hub

Keeps a Glowform room effect playing across every light in the room, with your phone closed.
Twinkly sets, WLED strips and Home Assistant lamps all play from one clock, so they stay in step.
Everything stays on your home network.

## How it works

1. Map your room and lights in the Glowform app, and connect the app to Home Assistant
   (Lights → Home Assistant).
2. Install and start this add-on. It shows up in Home Assistant as `sensor.glowform_hub`,
   which is how the app finds it.
3. In the app, play an effect across a room, then tap **Keep playing on Home Assistant**.
   The app renders one seamless loop of the effect for each light and hands it to the hub.
   You can close the app; the hub keeps playing, and picks the show back up after a restart.

The hub talks to Twinkly over its local real-time API and to WLED over DDP (UDP 4048), and
changes Home Assistant lamps through Home Assistant itself, about once a second with a soft fade.

## Starting and stopping from automations

Home Assistant can start and stop the last show the app sent, for example at sunset:

```yaml
rest_command:
  glowform_play:
    url: "http://127.0.0.1:8796/api/play"
    method: post
  glowform_stop:
    url: "http://127.0.0.1:8796/api/stop"
    method: post
```

Then call `rest_command.glowform_play` or `rest_command.glowform_stop` in any automation.

## Options

- `port`: the hub's port on your Home Assistant machine (default 8796).
- `lamp_updates_per_second`: how often Home Assistant lamps change colour (default 1).

## Security

Requests from other devices must carry a Home Assistant access token, which the hub checks with
Home Assistant. The app uses the token you already gave it. Requests from the Home Assistant
machine itself are trusted.
