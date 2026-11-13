implement Notesfs;

#
# Writable notes service.
#
# listen runs this with the connection on fd 0/1.  The service creates a
# directory in the guest root and exports it, so the client can create,
# read, write and remove ordinary note files.  The guest root is on the
# pod's persistent root image, so the notes survive a replica restart.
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

	if(sys->create("/notes", Sys->OREAD, Sys->DMDIR|8r777) == nil)
		;	# already exists

	put("/notes/status", "ok\n");
	put("/notes/README", "One file per note.  The filename is the title.\n");

	if(sys->export(sys->fildes(0), "/notes", Sys->EXPASYNC) < 0)
		sys->fprint(stderr(), "notesfs: export: %r\n");
}
