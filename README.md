# Photo Copier for Windows

Insert a photo CD or DVD. Every photo on it is copied to `<save folder>\<disc name>\`, and the disc is ejected with a notification when everything is saved. It runs in a console window and handles several disc drives at once.

## Start it

```bat
python photo_copier.py "E:\Photos"
```

| Command | What it does |
| --- | --- |
| `python photo_copier.py "E:\Photos"` | Watch for discs and save to `E:\Photos` |
| `python photo_copier.py` | Use the folder from last time |
| `python photo_copier.py "E:\Photos" --source F:\` | Copy one folder or drive now, then exit |
| `python photo_copier.py --no-eject` | Leave discs in the drive when done |

It needs Python 3.8 or newer. There is nothing to `pip install`.

## What it does

- **Copies photos only** (JPG, PNG, HEIC, camera raw and similar), and skips photos that are already saved.
- **Keeps the disc in if anything fails.** Take it out and put it back in to retry.
- **Ignores mounted disc images** (`.iso`), which are often app installers.
- **Stops with one clear message** if the disc comes out early or the save folder's drive is full or missing.

## Use your own icon

Replace `icon.png` with another PNG of the same name. It is used for the notifications.

## Files it keeps

Settings and log: `%APPDATA%\DvdPhotoCopier`

## Tests

```bat
python -m unittest discover tests
```

## License

[MIT](LICENSE)
