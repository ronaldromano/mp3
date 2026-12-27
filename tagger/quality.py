"""Calidad real del audio: hasta qué frecuencia llegan los agudos y si hay saturación.

Un MP3 recodificado desde baja calidad conserva el corte de agudos del original
(por ejemplo 16 kHz para 128 kbps) aunque declare 320 kbps y ocupe lo mismo.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

try:
    import miniaudio
    import numpy as np
except ImportError:
    miniaudio = None
    np = None

WINDOW = 8192
MAX_WINDOWS = 48
CHART_POINTS = 160

LEVELS = (
    (19.5, "Excelente", "≈ 256-320 kbps", 5),
    (18.5, "Muy buena", "≈ 192-256 kbps", 4),
    (17.0, "Buena", "≈ 160 kbps", 3),
    (15.0, "Regular", "≈ 128 kbps", 2),
    (0.0, "Mala", "≤ 96 kbps", 1),
)


@dataclass
class AudioQuality:
    analyzed: bool
    cutoff_khz: float = 0.0
    label: str = "Sin analizar"
    equivalent: str = ""
    stars: int = 0
    clipping: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    problems: list[str] = field(default_factory=list)
    spectrum: list[float] = field(default_factory=list)

    @property
    def score(self) -> float:
        penalty = 8.0 if self.clipping else 0.0
        penalty += 2.0 if self.channels == 1 else 0.0
        return self.cutoff_khz - penalty

    @property
    def stars_text(self) -> str:
        return "★" * self.stars + "☆" * (5 - self.stars) if self.analyzed else "—"


def available() -> bool:
    return miniaudio is not None and np is not None


def analyze(path: Path, declared_kbps: int = 0) -> AudioQuality:
    if not available():
        return AudioQuality(analyzed=False, problems=["Instala numpy y miniaudio para analizar el audio"])
    try:
        info = miniaudio.mp3_get_file_info(str(path))
        decoded = miniaudio.decode_file(
            str(path),
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=info.nchannels,
            sample_rate=info.sample_rate,
        )
    except Exception as exc:
        return AudioQuality(analyzed=False, problems=[f"No se pudo decodificar ({exc.__class__.__name__})"])

    interleaved = np.frombuffer(decoded.samples, dtype=np.float32)
    channels = max(info.nchannels, 1)
    usable = interleaved.size - interleaved.size % channels
    samples = interleaved[:usable].reshape(-1, channels).mean(axis=1)
    rate = info.sample_rate
    if samples.size < WINDOW * 4:
        return AudioQuality(analyzed=False, problems=["Audio demasiado corto para analizar"])

    spectrum_db = _average_spectrum(samples)
    freqs = np.fft.rfftfreq(WINDOW, d=1 / rate)
    cutoff = _cutoff_khz(spectrum_db, freqs)
    clipping = _clipping_ratio(interleaved[:usable].reshape(-1, channels))

    label, equivalent, stars = LEVELS[-1][1:]
    for minimum, name, eq, level_stars in LEVELS:
        if cutoff >= minimum:
            label, equivalent, stars = name, eq, level_stars
            break

    if clipping:
        stars = max(1, stars - 2)
        label = f"{label}, saturado"
    problems: list[str] = []
    if declared_kbps >= 192 and stars <= 2 and not clipping:
        problems.append(f"Falso {declared_kbps} kbps: suena como {equivalent.replace('≈ ', '')}")
    if clipping:
        problems.append(f"Saturado ({clipping:.1%}): puede sonar distorsionado")
    if info.nchannels == 1:
        problems.append("Mono (sin estéreo)")
    if rate < 44100:
        problems.append(f"Frecuencia de muestreo baja ({rate} Hz)")

    return AudioQuality(
        analyzed=True,
        cutoff_khz=round(cutoff, 1),
        label=label,
        equivalent=equivalent,
        stars=stars,
        clipping=clipping,
        sample_rate=rate,
        channels=info.nchannels,
        problems=problems,
        spectrum=_chart_points(spectrum_db, freqs, rate / 2),
    )


def _average_spectrum(samples):
    start, end = int(samples.size * 0.1), int(samples.size * 0.9) - WINDOW
    positions = np.linspace(start, max(start, end), num=MAX_WINDOWS, dtype=int)
    window = np.hanning(WINDOW).astype(np.float32)
    power = np.zeros(WINDOW // 2 + 1)
    used = 0
    for position in positions:
        chunk = samples[position:position + WINDOW]
        if chunk.size < WINDOW or not np.any(chunk):
            continue
        power += np.abs(np.fft.rfft(chunk * window)) ** 2
        used += 1
    power /= max(used, 1)
    return 10 * np.log10(power + 1e-20)


def _cutoff_khz(spectrum_db, freqs) -> float:
    kernel = np.ones(9) / 9
    smooth = np.convolve(np.pad(spectrum_db, 4, mode="edge"), kernel, mode="valid")
    reference = np.median(smooth[(freqs >= 1000) & (freqs <= 6000)])
    floor = np.median(smooth[freqs >= freqs[-1] - 400])
    threshold = max(reference - 70, floor + 12)
    above = np.where((smooth > threshold) & (freqs >= 2000))[0]
    if not above.size:
        return 0.0
    return float(freqs[above[-1]] / 1000)


def _clipping_ratio(frames) -> float:
    """Fracción de muestras amontonadas en el máximo; 0 si los picos decrecen de forma natural."""
    values = np.abs(frames).ravel()
    if not values.size:
        return 0.0
    peak = float(values.max())
    if peak < 0.5:
        return 0.0
    top = np.count_nonzero(values >= peak * 0.98) / values.size
    below = np.count_nonzero((values >= peak * 0.88) & (values < peak * 0.93)) / values.size
    pile_up = (top / 0.02) / max(below / 0.05, 1e-9)
    return top if pile_up > 1.6 and top > 0.0005 else 0.0


def _chart_points(spectrum_db, freqs, nyquist: float) -> list[float]:
    reference = float(np.median(spectrum_db[(freqs >= 1000) & (freqs <= 6000)]))
    edges = np.linspace(0, max(nyquist, 1), CHART_POINTS + 1)
    points = []
    for low, high in zip(edges[:-1], edges[1:]):
        mask = (freqs >= low) & (freqs < high)
        value = float(spectrum_db[mask].mean()) - reference if mask.any() else -120.0
        points.append(max(min(value, 20.0), -100.0))
    return points
