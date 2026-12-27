"""Provider IDs and the rules for which one Kometa should key a title on."""

from __future__ import annotations

from dataclasses import dataclass

PROVIDER_LABELS = {"tmdb": "TMDb", "tvdb": "TVDb", "imdb": "IMDb", "mediux": "Mediux"}

# Kometa matches shows by TVDb ID and movies by TMDb ID; both accept an IMDb ID
# when the preferred one is absent.
KIND_PREFERENCE: dict[str, tuple[str, ...]] = {
    "show": ("tvdb", "imdb", "tmdb"),
    "movie": ("tmdb", "imdb"),
}


@dataclass(frozen=True)
class ProviderIds:
    tmdb: str | None = None
    tvdb: str | None = None
    imdb: str | None = None
    mediux: str | None = None

    @property
    def has_any(self) -> bool:
        """Whether a real provider ID (not just a Mediux ID) is known."""
        return bool(self.tmdb or self.tvdb or self.imdb)

    def preferred(
        self, kind: str, providers: tuple[str, ...] | None = None
    ) -> tuple[str, str] | None:
        """The (provider, key) Kometa matches `kind` on, or None if none is known."""
        for provider in providers or KIND_PREFERENCE[kind]:
            value = getattr(self, provider)
            if value:
                return provider, value
        return None

    def merged(self, other: ProviderIds) -> ProviderIds:
        """Fill this object's gaps from `other`; known values win."""
        return ProviderIds(
            tmdb=self.tmdb or other.tmdb,
            tvdb=self.tvdb or other.tvdb,
            imdb=self.imdb or other.imdb,
            mediux=self.mediux or other.mediux,
        )

    def alias_keys(self, kind: str) -> frozenset[str]:
        """Provider keys a title may already have been written under."""
        pairs = [("tmdb", self.tmdb), ("imdb", self.imdb), ("mediux", self.mediux)]
        if kind == "show":  # movies are never keyed on TVDb
            pairs.append(("tvdb", self.tvdb))
        return frozenset(f"{provider}-{value}" for provider, value in pairs if value)

    def summary(self) -> str:
        """"TMDb 1 | TVDb 2 | IMDb tt3" for progress output."""
        parts = (
            (label, getattr(self, provider))
            for provider, label in PROVIDER_LABELS.items()
            if provider != "mediux"
        )
        return " | ".join(f"{label} {value}" for label, value in parts if value)
