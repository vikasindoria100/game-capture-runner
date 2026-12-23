# game-capture-runner

Runs the quick asset pass for web games on GitHub's machines instead of a laptop.

For each game it:
1. opens the game's page in a headless browser and saves every file the game loads (`get_game.py`)
2. unpacks the pictures, sprite sheets, sounds, fonts and models (`assets.py`)
3. uploads the results to Google Drive with rclone (folders of more than 100 files go up as one .zip)

Start it from the **Actions** tab: choose **Capture game assets**, then **Run workflow**, and enter game slugs separated by commas (the last part of the game's link).

Needs one repository secret, `RCLONE_CONF`: an rclone config with a Google Drive remote named `gdrive`.
