from __future__ import annotations

from pathlib import Path
from typing import Optional, List, Dict
import re
import threading
import signal
import multiprocessing as mp
from multiprocessing import Process, Queue
import queue as queue_mod
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from tqdm import tqdm


CHUNK_SIZE = 512 * 1024
NUM_SEGMENTS = 8

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60

MAX_RETRIES_PER_EPISODE = 20
MAX_RETRIES_PER_SEGMENT = 5
INITIAL_RETRY_DELAY = 2.0
MAX_RETRY_DELAY = 60.0

# Secondi concessi ai worker per chiudersi da soli dopo Ctrl+C, poi vengono terminati.
GRACEFUL_STOP_TIMEOUT = 3.0

USER_AGENT = "Mozilla/5.0"

# Errori HTTP 4xx per cui ha senso riprovare; gli altri 4xx (404, 403, 410...) sono definitivi.
RETRYABLE_CLIENT_STATUSES = {408, 425, 429}


class DownloadStopped(Exception):
    """Sollevata nei worker quando il processo principale chiede lo stop (Ctrl+C)."""


def _build_session() -> requests.Session:
    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=0,
        status=3,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["HEAD", "GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=NUM_SEGMENTS * 2, pool_maxsize=NUM_SEGMENTS * 2)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    session.headers.update({"User-Agent": USER_AGENT})
    return session


def _is_retryable_exception(exc: Exception) -> bool:
    if isinstance(exc, DownloadStopped):
        return False

    if isinstance(exc, requests.exceptions.HTTPError):
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status is not None and 400 <= status < 500:
            return status in RETRYABLE_CLIENT_STATUSES
        return True

    if isinstance(exc, (requests.exceptions.RequestException, IOError)):
        return True

    return False


def _compute_retry_delay(attempt: int) -> float:
    delay = INITIAL_RETRY_DELAY * (2 ** (attempt - 1))
    return min(delay, MAX_RETRY_DELAY)


def _safe_unlink(path: Path) -> None:
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


def _prepare_tmp_file(tmp_path: Path, total_bytes: int) -> None:
    with open(tmp_path, "wb") as f:
        if total_bytes > 0:
            f.seek(total_bytes - 1)
            f.write(b"\0")


def _download_segment(
    session: requests.Session,
    url: str,
    start: int,
    end: int,
    tmp_path: str,
    advance_cb,
    abort_flag: threading.Event,
    stop_event,
    timeout: int,
) -> None:
    """Scarica i byte [start, end] scrivendoli nella stessa posizione del file temporaneo.

    Ogni segmento usa il proprio file handle e scrive in una regione disgiunta,
    quindi non serve un lock tra i thread. In caso di errore di rete il segmento
    riprende dall'ultimo byte scritto invece di ripartire da capo.
    """
    position = start

    with open(tmp_path, "r+b") as f:
        for attempt in range(1, MAX_RETRIES_PER_SEGMENT + 1):
            if position > end:
                return
            try:
                headers = {"Range": f"bytes={position}-{end}"}
                with session.get(
                    url,
                    headers=headers,
                    stream=True,
                    timeout=(CONNECT_TIMEOUT, timeout),
                ) as r:
                    r.raise_for_status()
                    if r.status_code != 206:
                        # Il server ha ignorato il Range: scrivere qui corromperebbe il file.
                        raise IOError(f"Il server non ha rispettato il Range (HTTP {r.status_code})")

                    f.seek(position)
                    for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                        if stop_event.is_set():
                            raise DownloadStopped()
                        if abort_flag.is_set():
                            return
                        if not chunk:
                            continue

                        remaining = end - position + 1
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        f.write(chunk)
                        position += len(chunk)
                        advance_cb(len(chunk))

                        if position > end:
                            break

                if position <= end:
                    raise IOError(
                        f"Segmento troncato: mancano {end - position + 1} byte (range {start}-{end})"
                    )
                return

            except Exception as e:
                if attempt >= MAX_RETRIES_PER_SEGMENT or not _is_retryable_exception(e) or abort_flag.is_set():
                    raise
                if stop_event.wait(_compute_retry_delay(attempt)):
                    raise DownloadStopped()


def _download_single_stream(
    session: requests.Session,
    url: str,
    tmp: Path,
    total_bytes: int,
    advance_cb,
    stop_event,
    timeout: int,
) -> None:
    written = 0
    with session.get(
        url,
        stream=True,
        timeout=(CONNECT_TIMEOUT, timeout),
    ) as r:
        r.raise_for_status()

        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                if stop_event.is_set():
                    raise DownloadStopped()
                if not chunk:
                    continue
                f.write(chunk)
                written += len(chunk)
                advance_cb(len(chunk))

    if total_bytes > 0 and written != total_bytes:
        raise IOError(f"Download incompleto: attesi {total_bytes} byte, ricevuti {written}")


def _download_segmented(
    session: requests.Session,
    url: str,
    tmp: Path,
    total_bytes: int,
    advance_cb,
    stop_event,
    timeout: int,
) -> None:
    _prepare_tmp_file(tmp, total_bytes)

    abort_flag = threading.Event()
    segment_errors: List[Exception] = []
    error_lock = threading.Lock()

    def run_segment(seg_start: int, seg_end: int):
        try:
            _download_segment(
                session=session,
                url=url,
                start=seg_start,
                end=seg_end,
                tmp_path=str(tmp),
                advance_cb=advance_cb,
                abort_flag=abort_flag,
                stop_event=stop_event,
                timeout=timeout,
            )
        except Exception as e:
            abort_flag.set()
            with error_lock:
                segment_errors.append(e)

    num_segments = max(1, min(NUM_SEGMENTS, total_bytes // CHUNK_SIZE))
    seg_size = total_bytes // num_segments
    threads: List[threading.Thread] = []

    for i in range(num_segments):
        seg_start = i * seg_size
        seg_end = (seg_start + seg_size - 1) if i < num_segments - 1 else (total_bytes - 1)

        t = threading.Thread(
            target=run_segment,
            args=(seg_start, seg_end),
            daemon=True,
        )
        threads.append(t)
        t.start()

    for t in threads:
        t.join()

    if segment_errors:
        # Se lo stop è stato richiesto, quello è il motivo "vero" dell'interruzione.
        for e in segment_errors:
            if isinstance(e, DownloadStopped):
                raise e
        raise segment_errors[0]


def _download_one_worker(
    name: str,
    url: str,
    download_dir_str: str,
    queue_result,
    stop_event,
    timeout: int = READ_TIMEOUT,
    max_retries: int = MAX_RETRIES_PER_EPISODE,
) -> None:
    # Il Ctrl+C lo gestisce SOLO il processo principale: su Windows il segnale arriva
    # a tutti i processi della console e, senza questa riga, ogni worker morirebbe
    # con un traceback KeyboardInterrupt lasciando messaggi a metà nella coda.
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        pass

    download_dir = Path(download_dir_str)
    dest = download_dir / name
    tmp = download_dir / f"{name}.tmp"

    session = _build_session()
    attempt_bytes = 0

    def advance_cb(n: int):
        nonlocal attempt_bytes
        attempt_bytes += n
        queue_result.put(("advance", name, n))

    try:
        for attempt in range(1, max_retries + 1):
            attempt_started = False
            attempt_bytes = 0

            try:
                if stop_event.is_set():
                    raise DownloadStopped()

                _safe_unlink(tmp)

                head = session.head(
                    url,
                    timeout=(CONNECT_TIMEOUT, 15),
                    allow_redirects=True,
                )
                head.raise_for_status()

                total_bytes = int(head.headers.get("content-length", 0) or 0)
                supports_range = (
                    head.headers.get("Accept-Ranges", "none").lower() == "bytes"
                    and total_bytes > 0
                )

                if attempt == 1:
                    queue_result.put(("start", name, total_bytes))

                attempt_started = True

                if supports_range:
                    _download_segmented(
                        session=session,
                        url=url,
                        tmp=tmp,
                        total_bytes=total_bytes,
                        advance_cb=advance_cb,
                        stop_event=stop_event,
                        timeout=timeout,
                    )
                else:
                    _download_single_stream(
                        session=session,
                        url=url,
                        tmp=tmp,
                        total_bytes=total_bytes,
                        advance_cb=advance_cb,
                        stop_event=stop_event,
                        timeout=timeout,
                    )

                tmp.replace(dest)
                queue_result.put(("done", name, None))
                return

            except DownloadStopped:
                raise

            except Exception as e:
                _safe_unlink(tmp)

                # Il tentativo riparte da zero: tolgo dalla barra i byte già contati.
                if attempt_bytes:
                    queue_result.put(("advance", name, -attempt_bytes))
                    attempt_bytes = 0

                if attempt >= max_retries or not _is_retryable_exception(e):
                    raise

                delay = _compute_retry_delay(attempt)
                if attempt_started:
                    queue_result.put(
                        ("retry_wait", name, f"{type(e).__name__}: {e} --- nuovo tentativo tra {delay:.1f}s")
                    )
                if stop_event.wait(delay):
                    raise DownloadStopped()

        raise RuntimeError("Retry esauriti")

    except DownloadStopped:
        _safe_unlink(tmp)
        queue_result.put(("stopped", name, None))

    except Exception as e:
        _safe_unlink(tmp)
        queue_result.put(("error", name, f"{type(e).__name__}: {e}"))

    finally:
        try:
            session.close()
        except Exception:
            pass


class AnimeWebSite:
    def __init__(self, url: str):
        self.url = url
        self.incomplete = False
        self.airing = False
        self.n_episodi= -1
        self.name: Optional[str] = None
        self._indexanime = 1

    def _sanitize_name(self, value: str) -> str:
        value = (value or "Anime").strip()
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', value)
        value = re.sub(r'\s+', ' ', value).strip(' .')
        return value or 'Anime'

    def _anime_dir_name(self) -> str:
        return self._sanitize_name(self.name or 'Anime')

    def _create_or_check_download_dir(self) -> tuple[Path, set[str]]:
        download_dir = Path.cwd() / self._anime_dir_name()
        download_dir.mkdir(parents=True, exist_ok=True)
        downloaded = {
            f.name for f in download_dir.iterdir()
            if f.is_file() and f.suffix.lower() == '.mp4'
        }
        return download_dir, downloaded

    def _create_airing_file(self, directory: Path) -> None:
        airing_file = directory / '.url'
        if self.airing and not airing_file.exists():
            airing_file.write_text(self.url, encoding='utf-8')

    def _create_incomplete_file(self, directory: Path) -> Path:
        incomplete_file = directory / '.incomplete'
        if not incomplete_file.exists():
            incomplete_file.write_text(self.url, encoding='utf-8')
        return incomplete_file

    def _remove_incomplete_file(self, incomplete_file: Path) -> None:
        if incomplete_file.exists():
            incomplete_file.unlink()

    def _cleanup_tmp_files(self, download_dir: Path, pending: List[Dict]) -> None:
        for ep in pending:
            tmp = download_dir / f"{ep['name']}.tmp"
            _safe_unlink(tmp)

    def downloadAnime(
        self,
        start: int = -1,
        listEpisodi: Optional[List[Dict]] = None,
        max_workers: int = 12,
    ):
        if not listEpisodi:
            raise Exception('Lista episodi vuota o non recuperata')

        max_workers = max(1, int(max_workers))

        download_dir, already_downloaded = self._create_or_check_download_dir()
        incomplete_file = self._create_incomplete_file(download_dir)
        self._create_airing_file(download_dir)
        self.incomplete = True

        pending: List[Dict] = []
        pending_names = set()
        for ep in listEpisodi:
            if ep['name'] in pending_names:
                # Stesso file di destinazione: due worker si sovrascriverebbero a vicenda.
                tqdm.write(f"[SKIP] {ep['name']} duplicato nella lista")
            elif ep['name'] in already_downloaded:
                tqdm.write(f"[SKIP] {ep['name']} già scaricato")
            elif not ep.get('url'):
                tqdm.write(f"[SKIP] {ep['name']} --- nessun URL")
            else:
                pending.append(ep)
                pending_names.add(ep['name'])

        if not pending:
            self._remove_incomplete_file(incomplete_file)
            self.incomplete = False
            return True

        total_eps = len(pending)
        tqdm.write(f"\nScarico {total_eps} episodi in: {download_dir}")
        tqdm.write("Ctrl+C per fermare (premi di nuovo per uscire subito)\n")

        stop_event = threading.Event()   # stop richiesto nel processo principale
        force_event = threading.Event()  # secondo Ctrl+C: niente attesa, termina subito

        def _sigint_handler(sig, frame):
            if stop_event.is_set():
                force_event.set()
            else:
                stop_event.set()

        original_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _sigint_handler)

        failed: List[str] = []
        download_dir_str = str(download_dir)
        result_queue: Queue = mp.Queue()
        worker_stop = mp.Event()          # condiviso con i worker per uno stop pulito
        processes: Dict[str, Process] = {}  # nome episodio -> processo ancora da raccogliere
        finished = set()                    # episodi per cui è arrivato done/error/stopped
        started = 0
        completed = 0
        total_bytes_expected = 0

        def _handle_message(msg) -> None:
            nonlocal completed, total_bytes_expected
            msg_type, name, value = msg

            if msg_type == 'start':
                if value and value > 0:
                    total_bytes_expected += int(value)
                    bytes_bar.total = total_bytes_expected
                    bytes_bar.refresh()

            elif msg_type == 'advance':
                bytes_bar.update(int(value))

            elif msg_type == 'retry_wait':
                tqdm.write(f"[RETRY] {name}: {value}")

            elif msg_type in ('done', 'error'):
                if name in finished:
                    return
                finished.add(name)
                completed += 1
                episodes_bar.update(1)
                if msg_type == 'done':
                    tqdm.write(f"[OK]  {name}")
                else:
                    failed.append(name)
                    tqdm.write(f"[ERR] {name}: {value}")

            elif msg_type == 'stopped':
                finished.add(name)

        def _drain_queue(handle: bool = True) -> None:
            while True:
                try:
                    msg = result_queue.get_nowait()
                except (queue_mod.Empty, OSError, ValueError):
                    return
                if handle:
                    _handle_message(msg)

        try:
            with tqdm(total=total_eps, desc='Episodi completati', unit='ep', dynamic_ncols=True, position=0) as episodes_bar, \
                 tqdm(total=0, desc='Dati scaricati', unit='B', unit_scale=True, unit_divisor=1024, dynamic_ncols=True, position=1) as bytes_bar:

                while completed < total_eps and not stop_event.is_set():
                    while not stop_event.is_set() and started < total_eps and len(processes) < max_workers:
                        ep = pending[started]
                        # Al processo passo solo stringhe: l'oggetto episodio della libreria
                        # non serve al worker e su Windows (spawn) andrebbe serializzato.
                        p = Process(
                            target=_download_one_worker,
                            args=(ep['name'], ep['url'], download_dir_str, result_queue, worker_stop),
                            daemon=True,
                        )
                        p.start()
                        processes[ep['name']] = p
                        started += 1

                    if stop_event.is_set():
                        break

                    try:
                        _handle_message(result_queue.get(timeout=0.2))
                    except queue_mod.Empty:
                        pass
                    except InterruptedError:
                        # Su Windows il Ctrl+C interrompe l'attesa sulla pipe: l'handler
                        # ha già impostato stop_event, il ciclo esce al prossimo controllo.
                        continue

                    dead = [name for name, p in processes.items() if not p.is_alive()]
                    if dead:
                        # Un processo che ha già scritto il suo ultimo messaggio lo ha anche
                        # già spedito sulla pipe: svuoto la coda prima di decidere.
                        _drain_queue()
                        for name in dead:
                            p = processes.pop(name)
                            p.join(timeout=0.05)
                            if name not in finished:
                                # Il worker è morto senza riportare l'esito (crash, memoria,
                                # kill esterno...): senza questo controllo il ciclo non
                                # raggiungerebbe mai total_eps e resterebbe appeso.
                                _handle_message(('error', name, f"processo terminato inaspettatamente (exit code {p.exitcode})"))

        finally:
            if stop_event.is_set():
                tqdm.write("\n[!] Interruzione richiesta, chiudo i download in corso...")
                worker_stop.set()
                deadline = time.monotonic() + GRACEFUL_STOP_TIMEOUT
                while (
                    any(p.is_alive() for p in processes.values())
                    and time.monotonic() < deadline
                    and not force_event.is_set()
                ):
                    _drain_queue(handle=False)  # le barre sono già chiuse
                    time.sleep(0.1)

            for p in processes.values():
                try:
                    if p.is_alive():
                        p.terminate()
                    p.join(timeout=2)
                except Exception:
                    pass

            try:
                result_queue.close()
                result_queue.cancel_join_thread()
            except Exception:
                pass

            signal.signal(signal.SIGINT, original_sigint)

        if stop_event.is_set():
            tqdm.write("[!] Download interrotto.")
            self._cleanup_tmp_files(download_dir, pending)
            raise KeyboardInterrupt

        if failed:
            tqdm.write(f"\n[WARN] {len(failed)} episodi falliti:")
            for name in failed:
                tqdm.write(f"  - {name}")
            return failed

        self._remove_incomplete_file(incomplete_file)
        self.incomplete = False
        return True
