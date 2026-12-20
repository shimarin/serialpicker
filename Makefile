# serialpicker — install / uninstall.
#
# The default prefix depends on who is installing:
#
#   root            ->  /usr/local
#   normal user     ->  ~/.local
#
# Override it with, e.g.:  make install PREFIX=/opt/serialpicker
# For packaging (staged installs) use:  make install DESTDIR=/tmp/stage
#
# `make install` places the picker in $(PREFIX)/bin/serialpicker — the ".py"
# suffix is dropped — and the desktop entry in $(PREFIX)/share/applications/,
# with its Exec= line rewritten to the installed location.

CURRENT_UID := $(shell id -u)
ifeq ($(CURRENT_UID),0)
PREFIX ?= /usr/local
else
PREFIX ?= $(HOME)/.local
endif

BINDIR := $(PREFIX)/bin
APPDIR := $(PREFIX)/share/applications

APP := serialpicker
DESKTOP := org.serialpicker.Console.desktop
SRC := serialpicker.py

.PHONY: all install uninstall

all:

install:
	install -d $(DESTDIR)$(BINDIR)
	install -m 755 $(SRC) $(DESTDIR)$(BINDIR)/$(APP)
	install -d $(DESTDIR)$(APPDIR)
	sed 's|^Exec=.*|Exec=$(BINDIR)/$(APP)|' $(DESKTOP) \
		> $(DESTDIR)$(APPDIR)/$(DESKTOP)
	chmod 644 $(DESTDIR)$(APPDIR)/$(DESKTOP)
	@if [ -z "$(DESTDIR)" ] && command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database $(APPDIR) >/dev/null 2>&1 || true; \
	fi
	@echo "Installed $(DESTDIR)$(BINDIR)/$(APP)"
	@echo "Make sure $(BINDIR) is in your PATH."

uninstall:
	rm -f $(DESTDIR)$(BINDIR)/$(APP)
	rm -f $(DESTDIR)$(APPDIR)/$(DESKTOP)
	@if [ -z "$(DESTDIR)" ] && command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database $(APPDIR) >/dev/null 2>&1 || true; \
	fi
