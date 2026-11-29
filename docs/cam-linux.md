# NZXT CAM on Linux

The Linux implementation builds on OpenKraken 0.5.1 (upstream commit
`f7d4764`) and liquidctl 1.16.0.

## Windows reference

The [NZXT update manifest](https://nzxt-app.nzxt.com/latest.yml) identified
CAM 4.76.9 on 23 November 2026. The [full x64 installer](https://nzxt-app.nzxt.com/NZXT%20CAM%20Setup%204.76.9.exe)
matched the manifest's SHA-512 digest. The local installer is
`~/.cache/cam-linux/reference/NZXT-CAM-4.76.9-x64.exe`. Its SHA-256 digest is
`24984731180f4ab831dbfe012cffff34acc3689b283b4c513c558e809a3a2b41`.

The NSIS archive contains an x64 Electron application and a Windows-native
`cam-core` module, helper, service and drivers. The helper imports Windows
device and performance libraries, including SetupAPI, CfgMgr32 and PDH. The
Linux implementation reads system sensors through Linux interfaces and uses
liquidctl for device commands.

## Kraken Z73 on Ubuntu

The device reports USB ID `1e71:3008` and firmware 5.11.0. On this machine:

- **LCD → Sensor screen (rendered) → GPU dial + CPU / liquid** selects the new dial.
  The marker uses a GPU temperature scale of 20–100 °C. CPU and liquid
  temperatures appear below it. OpenKraken sends frames through the full
  static-upload path to the cooler's 240 × 240 screen.
- **Cooling** controls the pump and fan output. The test changed fan duty and
  the device reported the requested value, while fan tachometer stayed at
  0 RPM. The test changed the pump curve and the pump responded.
- **Lighting** shows the external RGB header. The hardware reported HUE+
  accessories and the new route calls liquidctl's native external channel.
  Physical LED output after changing a colour has yet to be verified.
- OpenKraken has a KDE application-menu entry and starts minimized on login.
  Live readings continue in the background while the application is running.

## Remaining CAM coverage

The [official device matrix](https://support.nzxt.com/hc/en-us/articles/23374204635291-Is-my-NZXT-Device-Compatible-with-NZXT-CAM)
also includes standalone RGB and fan controllers, other Kraken generations,
motherboards, mice, keyboards, audio devices and monitors. CAM's firmware
update path, GIF search provider and full PC monitoring features also need
separate Linux implementations.

## Sharing LCD styles

Use the folder icon next to **Style** to open `~/.config/openkraken/styles`.
Copy compatible `.json` style files into that folder to see them in the style
picker. **Export…** exports the selected style, including
the customised layout of the GPU dial or the liquid ring colour.

[Thermal bars](../openkraken/resources/thermal-bars.json) is a portable
example with a background, text, live metrics and progress bars. Positions
and font sizes are in pixels on the 640 × 640 rendering canvas.

**New theme…** and **Edit…** open the custom theme editor.
Standalone themes can contain text, live readings, bars, arcs, rectangles,
ellipses, and history graphs. Elements are drawn in list order. The editor
lets you drag them and edit positions, sizes, colours, units, and scales.
Saved files in the styles folder can be copied to another installation.

## Preventing the Liquid Temp flash

With **Sensor screen (rendered)** active, a nonzero LCD self-heal interval
temporarily selects the firmware's Liquid Temp screen before restoring the
rendered frame. On an existing installation, quit OpenKraken and set these
top-level keys in `~/.config/openkraken/config.json`:

```json
{
  "lcd_selfheal_boot_interval_s": 0.0,
  "lcd_selfheal_interval_s": 0.0
}
```

Merge the keys into the existing configuration to keep the selected theme,
orientation and cooling curves. Relaunch OpenKraken. The change disables the
scheduled display-mode cycle. It also removes its automatic recovery if the
display later goes blank while frame uploads still report success. Restarting
OpenKraken reinitializes the display in that case. The startup display
initialization still runs once.
