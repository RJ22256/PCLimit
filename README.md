# PCLimit

Control your PC's FPS cap from your phone. Drag a slider from **Off** up to **144 FPS** and the new cap is applied right away.

PCLimit works on its own. It sets the **NVIDIA driver's built-in Max Frame Rate limiter** (the same setting as in NVIDIA Control Panel) directly through NVAPI, so you don't need RivaTuner, MSI Afterburner or any other tool.

## Features

- Phone app with a big FPS readout, a slider (Off, then 20–144), ±1 and ±5 buttons, and presets for Off, 30, 60, 75, 120 and 144
- Installs to your phone's home screen like a normal app (Android and iPhone)
- Picks up changes made on the PC and shows whether it's connected
- Protected by a pairing key, so other people on your Wi-Fi can't change your settings
- A single Python file that uses only the standard library, so there's nothing extra to install

## Requirements

- Windows 10 or 11 with an **NVIDIA GPU**
- [Python 3.8+ (64-bit)](https://www.python.org/downloads/). During setup, tick **"Add python.exe to PATH"**.
- A phone on the **same Wi-Fi network** as the PC

## Setup

1. Download `PCLimit-vX.X.X.zip` from [Releases](../../releases) and extract it.
2. Double-click **`Start PCLimit.bat`** and click **Yes** on the admin prompt. Saving driver settings needs admin rights.
3. If Windows Firewall asks, allow access on **Private networks**.
4. The window shows an address like `http://192.168.1.20:8765/?t=A1B2C3`. Open that address on your phone.
5. Install it to your home screen:
   - **Android (Chrome):** ⋮ menu → *Add to Home screen*
   - **iPhone (Safari):** Share → *Add to Home Screen*

Keep the PCLimit window open on your PC while you use the app.

## Options

```
python pclimit.py --port 9000   # use a different port
python pclimit.py --demo        # try the phone app without changing anything
```

To change your pairing key, delete `pclimit_config.json` and start PCLimit again.

## Notes

- The cap is set in the driver's **global** profile. If a game has its own Max Frame Rate set in NVIDIA Control Panel, that setting takes priority over PCLimit's.
- Most games pick up the new cap straight away. If a game doesn't, alt-tab out and back in, or restart the game.
- The NVIDIA limiter doesn't go below 20 FPS. **Off** removes the cap.
- AMD and Intel GPUs aren't supported yet.
