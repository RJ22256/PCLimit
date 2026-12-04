# PCLimit

Control your PC's FPS cap from your phone. Drag a slider from **Off** up to **144 FPS** and the cap is applied right away.

- **PCLimit.exe** runs on your PC, in a black-and-green NVIDIA-style window.
- **PCLimit.apk** is the Android app. It finds your PC on your Wi-Fi automatically.

PCLimit works on its own. It sets the **NVIDIA driver's built-in Max Frame Rate limiter** (the same setting as in NVIDIA Control Panel) directly, so you don't need RivaTuner, Afterburner or any other tool.

## Download

Get **PCLimit.exe** and **PCLimit.apk** from [Releases](../../releases).

## Setup

**On your PC (Windows with an NVIDIA GPU)**
1. Run **PCLimit.exe** and click **Yes** on the admin prompt. Saving driver settings needs admin rights.
2. If Windows Firewall asks, allow access on **Private networks**.
3. Leave the window open. It shows your **pairing key**.

**On your phone (Android)**
1. Install **PCLimit.apk**. If Android asks, allow installs from your browser or file manager.
2. Open PCLimit and tap **Find my PC**.
3. Enter the pairing key shown on your PC, then tap **Connect**.

You can control the cap from either the phone or the PC window. Changes show up on both.

**iPhone:** open the address shown in the PC window in Safari, then tap Share → *Add to Home Screen*.

## Features

- **Real time**: changes stream to your PC as you drag, and every phone and the PC window stay in sync instantly
- Smooth animations throughout, plus haptic ticks on Android
- A slider from Off up to 144, ±1 and ±5 buttons (hold to repeat), and presets for Off, 30, 60, 75, 120 and 144
- Automatic PC discovery on your Wi-Fi, so you don't have to type an IP address
- Pairing-key protection, so other people on your network can't change your settings
- Picks up changes made in NVIDIA Control Panel
- Demo mode, so you can try it on a PC without an NVIDIA GPU

## Notes

- The cap is set in the driver's **global** profile. If a game has its own Max Frame Rate set in NVIDIA Control Panel, that setting takes priority over PCLimit's.
- Most games pick up the new cap straight away. If a game doesn't, alt-tab out and back in, or restart the game.
- The NVIDIA limiter doesn't go below 20 FPS. **Off** removes the cap.
- AMD and Intel GPUs aren't supported yet.
- PCLimit uses TCP port 8765 for the app and UDP port 8766 for discovery.
- To get a new pairing key, delete `%APPDATA%\PCLimit\config.json`.

## Building

GitHub Actions builds both files on every push. To publish a release, go to **Actions → Build → Run workflow**. That builds both files and publishes a release with them attached.

Run from source (Python 3.8+ 64-bit, standard library only):

```
python pclimit.py           # desktop window
python pclimit.py --nogui   # console only
python pclimit.py --demo    # try it without changing anything
```

The Android app is in `android/`. To build it, run `gradle assembleRelease` with JDK 17 and the Android SDK.

PCLimit isn't affiliated with NVIDIA.
