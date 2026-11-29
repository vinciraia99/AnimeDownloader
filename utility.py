import os
import string
import sys

import progressbar
import requests
from progressbar import DataSize, FileTransferSpeed, Bar, Percentage
from AnimeWorld import AnimeWorld

pbar = None


def customPrint(text: string):
    print(text)
    sendTelegram(text)


def cleanProgram(anime):
    if anime is not None:
        if anime.incomplete is True:
            print()
            print("Pulisco i file temporanei...")
            for file in os.listdir(os.getcwd()):
                if os.path.isdir(file):
                    for subpath in os.listdir(os.path.join(os.getcwd(), file)):
                        if subpath.endswith(".tmp"):
                            os.remove(os.path.join(os.getcwd(), file, subpath))
                if file.endswith(".tmp"):
                    os.remove(file)
    print("Chiudo il programma")
    sys.exit(0)

def getAnimeClass(url: string):
    if "animeworld" in url:
        return AnimeWorld(url)


def progressBar(block_num, block_size, total_size):
    global pbar
    if pbar is None:
        widgets = ['Download in corso:', Percentage(), ' ',
                   Bar(marker='#'), ' ',
                   FileTransferSpeed(), ' ', DataSize(), "/",
                   DataSize(variable="max_value"), ' ', progressbar.ETA(format='ETA:%(eta)8s')]
        pbar = progressbar.ProgressBar(maxval=total_size, widgets=widgets)
        pbar.start()

    downloaded = block_num * block_size
    if downloaded < total_size:
        pbar.update(downloaded)
    else:
        pbar.finish()
        pbar = None


percentuale = 0


def sendTelegram(msg: string):
    setting = os.path.join(os.getcwd(), "telegram.setting")
    if not os.path.exists(setting):
        return
    try:
        with open(setting, 'r', encoding='utf-8') as file:
            token = file.readline().strip()
            chat = file.readline().strip()
        # params= fa l'URL-encoding: a capo, '&', '#' ecc. non troncano più il messaggio.
        requests.get(
            f"https://api.telegram.org/bot{token}/sendMessage",
            params={"chat_id": chat, "text": msg},
            timeout=10,
        )
    except Exception as e:
        # Una notifica fallita non deve mai bloccare o far crashare il download.
        print(f"[WARN] Notifica Telegram non inviata: {type(e).__name__}")
