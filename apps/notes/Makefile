PURGATORIO ?= /home/scott/Repo/purgatorio
LIMBO = $(PURGATORIO)/Linux/386/bin/limbo
MODULE = $(PURGATORIO)/module

all: notesfs.dis

notesfs.dis: notesfs.b
	$(LIMBO) -I$(MODULE) notesfs.b

clean:
	rm -f notesfs.dis
