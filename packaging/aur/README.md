# AUR package

`PKGBUILD` and `.SRCINFO` for https://aur.archlinux.org/packages/pacdelta,
built from the tagged GitHub release.

Publish (needs an AUR account with an SSH key):

    git clone ssh://aur@aur.archlinux.org/pacdelta.git aur-pacdelta
    cp PKGBUILD .SRCINFO aur-pacdelta/
    cd aur-pacdelta && git add PKGBUILD .SRCINFO && git commit -m "pacdelta 0.1.0" && git push

New release: tag `vX.Y.Z` (matching `__version__`), then here set `pkgver`,
reset `pkgrel=1`, run `updpkgsums` and `makepkg --printsrcinfo > .SRCINFO`,
test with `makepkg -f`, and publish as above.
