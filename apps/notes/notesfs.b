implement Notesfs;

#
# Writable notes service.
#
# listen runs this with the connection on fd 0/1.  The service creates
# /srv/notes in the guest root and exports /srv, so the fleet namespace
# sees a "notes" directory and does not collide with other apps.  The
# guest root is on the pod's persistent root image, so notes survive a
# replica restart.
#
include "sys.m";
	sys: Sys;

include "draw.m";

Notesfs: module {
	init: fn(nil: ref Draw->Context, args: list of string);
};

stderr(): ref Sys->FD
{
	return sys->fildes(2);
}

mkdir(path: string)
{
	if(sys->create(path, Sys->OREAD, Sys->DMDIR|8r777) == nil)
		;	# already exists
}

put(path, text: string)
{
	fd := sys->open(path, Sys->OWRITE|Sys->OTRUNC);
	if(fd == nil)
		fd = sys->create(path, Sys->OWRITE, 8r666);
	if(fd == nil){
		sys->fprint(stderr(), "notesfs: create %s: %r\n", path);
		return;
	}
	b := array of byte text;
	sys->write(fd, b, len b);
	fd = nil;
}

init(nil: ref Draw->Context, args: list of string)
{
	sys = load Sys Sys->PATH;

	mkdir("/srv");
	mkdir("/srv/notes");

	put("/srv/notes/status", "ok\n");
	put("/srv/notes/README", "One file per note.  The filename is the title.\n");

	if(sys->export(sys->fildes(0), "/srv", Sys->EXPASYNC) < 0)
		sys->fprint(stderr(), "notesfs: export: %r\n");
}
