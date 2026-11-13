PURGATORIO ?= /home/scott/Repo/purgatorio
LIMBO = $(PURGATORIO)/Linux/386/bin/limbo
MODULE = $(PURGATORIO)/module

all: payload.dis

payload.dis: payload.b
	$(LIMBO) -I$(MODULE) payload.b

install: payload.dis
	cp payload.dis $(PURGATORIO)/dis/payload.dis

clean:
	rm -f payload.dis
