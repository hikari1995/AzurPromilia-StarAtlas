"""Independent, pluggable feature modules built on top of the released main baseline.

Each submodule is gated by ``ap_map_overlay.feature_modules.is_enabled(<id>)``
so release maintainers can enable, disable, or cherry-pick individual features
without coupling them together.
"""
