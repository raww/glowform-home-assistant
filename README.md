# Glowform for Home Assistant

Keeps your Glowform room effects playing with your phone closed. Home Assistant plays each room's
effect on every light in it, Twinkly, WLED, pixel controllers and your Home Assistant lamps together, in time, and starts
it again after a restart.

It runs inside Home Assistant and answers on Home Assistant's own address with Home Assistant's own
sign-in, so there's no port to open, nothing to find on the network and no extra password.

## Install

1. **Add Glowform to HACS.** [HACS](https://hacs.xyz) is Home Assistant's community store.

   [![Open your Home Assistant and add this repository to HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=raww&repository=glowform-home-assistant&category=integration)

2. **Download it**, then restart Home Assistant.

3. **Add Glowform.** Nothing to fill in.

   [![Open your Home Assistant and add Glowform.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=glowform)

4. **Open the Glowform app** (signed in to Home Assistant under Lights → Home Assistant). It finds
   Glowform by itself. On Effects, pick a room, choose an effect and tap **Save**.

The app's Glowform Hub page (Lights → Home Assistant → Glowform Hub) shows the same steps and ticks
them off as you go.

## What you get

- **Glowform** in the sidebar: what's playing, each light and whether it's reachable, and your saved
  shows with Play and Stop.
- `switch.glowform_show`: turns the current show on and off.
- `select.glowform_saved_show`: picks a saved show (up to 12, one per room and effect).

Both work in automations, for example to start a show at sunset:

```yaml
automation:
  - alias: Lights on at sunset
    trigger:
      - platform: sun
        event: sunset
    action:
      - service: select.select_option
        target: { entity_id: select.glowform_saved_show }
        data: { option: "Northern Lights · Living Room" }
      - service: switch.turn_on
        target: { entity_id: switch.glowform_show }
```

## Lights

- **Twinkly**: real-time over UDP. Home Assistant needs to reach the light's address.
- **WLED**: DDP over UDP port 4048.
- **Pixel controllers**: sACN (E1.31), Art-Net or DDP, on the universe and start channel set in the app.
- **Home Assistant lamps** (Hue, Zigbee, Matter and so on): through `light.turn_on`, about once a
  second with a smooth fade, timed so they keep up with the strands.

## Moving from the Glowform Hub add-on

The integration replaces the add-on. Once Glowform is added, stop and uninstall the Glowform Hub
add-on, and remove its repository from the add-on store. Save each room's effect again from the app.

## Tests

```sh
pip install pytest-homeassistant-custom-component home-assistant-frontend
python -m pytest -q
```
