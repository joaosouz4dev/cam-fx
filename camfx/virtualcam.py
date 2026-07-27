"""Saida para a camera virtual CamFX via ARQUIVO mapeado.

O app escreve frames BGR num arquivo em C:\\ProgramData\\CamFX\\frame.bin, que o
source Media Foundation (rodando no Frame Server, outra sessao) le e entrega aos
aplicativos de video (Meet, Teams, Chrome, Zoom, Discord, etc.).

Usamos arquivo (nao memoria nomeada Global\\) porque o arquivo em ProgramData
cruza sessoes/contas sem exigir SeCreateGlobalPrivilege.

Layout (bate com mfcam/src/CamFXShared.h):
    [ header (magic,width,height,frame_seq,ts_qpc,consumers) ][ pixels BGR top-down ]
"""

from __future__ import annotations

import mmap
import os
import struct

import numpy as np

# RESOLUCAO DINAMICA: a saida acompanha a resolucao real da camera (nao mais
# fixa em 720p, que rebaixava cameras 1080p). O buffer compartilhado e
# dimensionado pelo MAXIMO suportado (1080p); cada frame grava sua largura/
# altura REAIS no header, e o driver C++ le width/height do header para saber
# o tamanho do frame corrente. WIDTH/HEIGHT abaixo sao o DEFAULT/legado; o
# tamanho do buffer e MAX_*.
WIDTH = 1280
HEIGHT = 720
BPP = 3

# Teto do buffer compartilhado. Precisa bater com CAMFX_MAX_* em CamFXShared.h.
MAX_WIDTH = 1920
MAX_HEIGHT = 1080
MAX_FRAME_BYTES = MAX_WIDTH * MAX_HEIGHT * BPP

# struct CamFXSharedHeader (pack 1), TEM QUE BATER com mfcam/src/CamFXShared.h:
#   LONG magic, width, height, frame_seq; LONGLONG ts_qpc; LONG consumers;
#   LONG neg_width, neg_height  -> 6 int32 + int64 + 2 int32 = 36 bytes.
# neg_width/neg_height: o DRIVER escreve a resolucao negociada com o app; o app
# le e envia frames nessa resolucao (loop bidirecional - evita a tarja preta).
_HEADER_FMT = "<iiiiqiii"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
_CONSUMERS_OFFSET = struct.calcsize("<iiiiq")          # 24 (inalterado)
_NEG_OFFSET = struct.calcsize("<iiiiqi")               # 28: neg_width, neg_height
# O arquivo mapeado tem sempre o tamanho MAXIMO; cada frame usa so os primeiros
# width*height*3 bytes apos o header.
TOTAL_BYTES = _HEADER_SIZE + MAX_FRAME_BYTES

MAGIC = 0x43414D46  # 'CAMF'

FRAME_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "CamFX")
FRAME_FILE = os.path.join(FRAME_DIR, "frame.bin")


def _ensure_file() -> None:
    os.makedirs(FRAME_DIR, exist_ok=True)
    # Garante o arquivo no tamanho MAXIMO (comporta ate 1080p). Um arquivo antigo
    # (header 28 bytes, versao 720p) precisa CRESCER para 36+.
    #
    # NAO usar open("wb"): "wb" TRUNCA, e truncar falha (Errno 22) se outro
    # processo ja MAPEOU o arquivo (ex.: um CamFX/driver aberto durante uma
    # atualizacao). Em vez disso, abrimos em "r+b" (nao trunca) e estendemos com
    # seek+truncate; so criamos do zero ("xb") se o arquivo nao existir. Assim a
    # migracao 720p->1080p funciona mesmo com o app aberto.
    try:
        exists = os.path.exists(FRAME_FILE)
        if exists and os.path.getsize(FRAME_FILE) >= TOTAL_BYTES:
            return  # ja no tamanho certo (ou maior)
        if exists:
            # cresce sem truncar (preserva a view mapeada de outros processos)
            with open(FRAME_FILE, "r+b") as f:
                f.seek(TOTAL_BYTES - 1)
                f.write(b"\x00")
        else:
            with open(FRAME_FILE, "wb") as f:
                f.write(b"\x00" * TOTAL_BYTES)
    except OSError:
        # Se ainda assim falhar (arquivo travado no tamanho antigo por um app
        # aberto), nao derruba: o mmap abaixo abre com o tamanho que houver e o
        # send respeita o buffer. O tamanho novo vale na proxima abertura limpa.
        pass


class CamFXVirtualCamera:
    """Escreve frames no arquivo compartilhado. Mesma interface do pyvirtualcam.

    A resolucao e DINAMICA: cada frame enviado define width/height no header
    (limitados ao MAX). O driver C++ le o header para saber o tamanho corrente.
    """

    def __init__(self, width: int = WIDTH, height: int = HEIGHT, fps: int = 30):
        # Resolucao alvo desta sessao (o send ajusta o frame recebido para ela,
        # limitada ao maximo do buffer). Nao mais travada em 720p.
        self.width = max(2, min(int(width) or WIDTH, MAX_WIDTH))
        self.height = max(2, min(int(height) or HEIGHT, MAX_HEIGHT))
        self.fps = fps
        self.device = "CamFX"
        self._seq = 0

        _ensure_file()
        self._fh = open(FRAME_FILE, "r+b")
        # Mapeia o tamanho REAL do arquivo. No caso normal e TOTAL_BYTES; pode
        # ser menor se a migracao 720p->1080p nao pode crescer o arquivo (outro
        # processo mapeado). Mapear alem do arquivo daria erro; por isso o min.
        _size = min(TOTAL_BYTES, os.path.getsize(FRAME_FILE)) or TOTAL_BYTES
        self._mm = mmap.mmap(self._fh.fileno(), _size)

    def send(self, frame_bgr: np.ndarray) -> None:
        """Envia um frame BGR na resolucao ALVO desta sessao (self.width x
        self.height, dinamica). Se o frame ja tem esse tamanho, e enviado SEM
        redimensionar (passthrough - preserva a nitidez da camera). So ajusta
        se o tamanho difere, e sem esticar (crop central no aspecto de saida)."""
        w_out, h_out = self.width, self.height

        if frame_bgr.shape[1] != w_out or frame_bgr.shape[0] != h_out:
            import cv2
            # Crop central no aspecto de saida para nao esticar cameras com
            # proporcao diferente (ex.: 4:3 para 16:9).
            h, w = frame_bgr.shape[:2]
            target = w_out / h_out
            src = w / h
            if abs(src - target) > 0.01:
                if src > target:
                    new_w = int(round(h * target))
                    x0 = (w - new_w) // 2
                    frame_bgr = frame_bgr[:, x0:x0 + new_w]
                else:
                    new_h = int(round(w / target))
                    y0 = (h - new_h) // 2
                    frame_bgr = frame_bgr[y0:y0 + new_h, :]
            frame_bgr = cv2.resize(frame_bgr, (w_out, h_out))
        if not frame_bgr.flags["C_CONTIGUOUS"]:
            frame_bgr = np.ascontiguousarray(frame_bgr)

        self._seq += 1
        # Escreve os pixels do frame (w_out*h_out*3 bytes) e depois o header com
        # a resolucao REAL. O buffer e maior (1080p), mas so usamos o inicio.
        # NAO sobrescreve 'consumers' (offset 24, heartbeat do driver): so os
        # 24 primeiros bytes (magic..ts_qpc).
        nbytes = w_out * h_out * BPP
        self._mm[_HEADER_SIZE:_HEADER_SIZE + nbytes] = frame_bgr.tobytes()
        header = struct.pack("<iiiiq", MAGIC, w_out, h_out, self._seq, 0)
        self._mm[0:24] = header

    def negotiated_resolution(self):
        """(w, h) que o DRIVER negociou com o app de video, ou None se ainda
        nao negociou (campo 0). O loop deve enviar frames NESSA resolucao para
        preencher todo o bitmap do driver (senao sobra tarja preta)."""
        try:
            raw = bytes(self._mm[_NEG_OFFSET:_NEG_OFFSET + 8])
            w, h = struct.unpack("<ii", raw)
            if w > 0 and h > 0 and w <= MAX_WIDTH and h <= MAX_HEIGHT:
                return w, h
        except Exception:
            pass
        return None

    def sync_to_negotiated(self) -> bool:
        """Se o driver negociou uma resolucao diferente da atual, ajusta a saida
        para casar. Retorna True se mudou. Chamado pelo loop a cada frame (barato:
        so le 8 bytes); quando o app de video troca a resolucao (ou uma webcam
        nova entra), o send passa a preencher o bitmap inteiro."""
        neg = self.negotiated_resolution()
        if neg is None:
            return False
        w, h = neg
        if w != self.width or h != self.height:
            self.width = w
            self.height = h
            return True
        return False

    def sleep_until_next_frame(self) -> None:
        # Dorme apenas o tempo restante ate o proximo frame, descontando o tempo
        # ja gasto no processamento. Antes dormia o intervalo inteiro, somando ao
        # tempo de processo e derrubando o FPS pela metade.
        import time

        period = 1.0 / max(1, self.fps)
        now = time.perf_counter()
        nxt = getattr(self, "_next_t", None)
        if nxt is None:
            self._next_t = now + period
            return
        remaining = nxt - now
        if remaining > 0:
            time.sleep(remaining)
            self._next_t = nxt + period
        else:
            # Atrasado: nao dorme e realinha o relogio para nao acumular.
            self._next_t = now + period

    def close(self) -> None:
        # Zera o magic para o leitor voltar a tela de espera.
        try:
            self._mm[0:4] = struct.pack("<i", 0)
        except Exception:
            pass
        try:
            self._mm.close()
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class DemandMonitor:
    """Detecta se a camera CamFX esta sendo consumida por algum app.

    O driver grava um heartbeat (GetTickCount, em ms) no campo 'consumers' a cada
    frame pedido. So ha pedido enquanto algum app consome a CamFX. Aqui lemos
    esse tick e comparamos com o tick atual: se foi atualizado recentemente, ha
    consumidor ativo; se ficou parado, ninguem esta usando.
    """

    _IDLE_MS = 1500  # sem heartbeat por mais que isso = ninguem consumindo

    def __init__(self):
        _ensure_file()
        self._fh = open(FRAME_FILE, "r+b")
        # Mapeia o tamanho real (ver nota em CamFXVirtualCamera.__init__). O
        # DemandMonitor so le o header (offsets baixos), entao qualquer tamanho
        # >= header serve.
        _size = min(TOTAL_BYTES, os.path.getsize(FRAME_FILE)) or TOTAL_BYTES
        self._mm = mmap.mmap(self._fh.fileno(), _size)
        import ctypes

        self._GetTickCount = ctypes.windll.kernel32.GetTickCount

    def _heartbeat(self) -> int:
        raw = bytes(self._mm[_CONSUMERS_OFFSET:_CONSUMERS_OFFSET + 4])
        # tick e gravado como LONG (pode dar negativo apos ~24.8 dias de uptime);
        # tratamos como uint32.
        return struct.unpack("<I", raw)[0]

    def in_use(self) -> bool:
        last = self._heartbeat()
        if last == 0:
            return False
        now = self._GetTickCount() & 0xFFFFFFFF
        delta = (now - last) & 0xFFFFFFFF
        return delta < self._IDLE_MS

    # Compatibilidade: 1 se em uso, 0 caso contrario.
    def consumer_count(self) -> int:
        return 1 if self.in_use() else 0

    def close(self):
        try:
            self._mm.close()
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass
