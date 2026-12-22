# iPhone → PC transfer

Send photos, videos, files or folders from an iPhone to a PC over the local Wi-Fi.
Nothing to install on the iPhone: everything happens in Safari.

- **Simple**: scan a QR code, pick your files, done.
- **Built for large files**: written straight to disk in 32 MB chunks, with automatic resume.
- **Local**: files go directly from the iPhone to the PC. No cloud, no account.
- **No dependencies**: Python 3.9+ and its standard library.

Developed and tested on Windows 11.

## Usage

1. Install [Python](https://www.python.org/downloads/) and tick "Add python.exe to PATH".
2. Double-click **`iPhone Transfer.bat`** (or run `python app.py`). A window opens with a QR code.
   If Windows Firewall asks, allow Python on your network.
3. On the iPhone, open the Camera, point it at the QR code and tap the link.
4. Pick "Photos, videos, files" or "A whole folder". The upload starts by itself.

Files land in the `Received` folder; the "Change…" button picks another one.
Keep the console window open during transfers: closing it stops the app.

On the iPhone, Share → "Add to Home Screen" keeps the page one tap away. The address stays the
same as long as the PC keeps the same IP address.

## Large files

- The page keeps the iPhone screen on while sending, by playing a tiny black silent video. This may
  pause music playing on the iPhone.
- iOS suspends Safari when the iPhone is locked or you switch apps. The upload then pauses, and
  resumes where it stopped when you return to the page.
- An existing file is never overwritten: the new one is named `name (2).ext`.
- Speed depends on the Wi-Fi. A 5 GHz network close to the router works best.

## Folders

"A whole folder" depends on the iOS version. If it only offers files, open the Files app, long-press
the folder, choose "Compress", and send the `.zip`: it is unzipped on arrival (this can be turned off).

## If the iPhone cannot open the page

- Check that both devices are on the same Wi-Fi (not a guest network, not mobile data).
- Turn off any VPN on the iPhone.
- In a browser other than Safari, allow it in Settings → Privacy & Security → Local Network.
- Check that the firewall lets Python accept incoming connections.
- The line under the QR code shows whether a phone has reached the PC.

## Security

The address contains a random secret code, and the control screen only answers to the PC itself.
Traffic is plain HTTP, so it is **not encrypted**: use the app on a network you trust, and close it
when you are done. Anyone with the link can send files to the destination folder.

## Settings

`config.json`, created on first launch, holds the destination folder (`dest`), the port (`port`),
automatic unzipping (`unzip`) and the secret code (`token`). Delete the `token` line to get a new
code; the old address then stops working. Do not share this file.

Command line: `python app.py [--port PORT] [--dest FOLDER] [--no-window]`

## Tests

```
python -m unittest discover tests
```

## License

[MIT](LICENSE)
