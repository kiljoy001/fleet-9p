implement Payload;

#
# A minimal Dis service payload.  `listen` runs this with the connection
# on fd 0/1; it builds a small tree and exports it as 9P.
#
include "sys.m";
	sys: Sys;

include "draw.m";

Payload: module {
	init: fn(nil: ref Draw->Context, args: list of string);
};

stderr(): ref Sys->FD
{
	return sys->fildes(2);
}

put(path, text: string)
{
	fd := sys->create(path, Sys->OWRITE, 8r666);
	if(fd == nil){
		sys->fprint(stderr(), "payload: create %s: %r\n", path);
		return;
	}
	b := array of byte text;
	sys->write(fd, b, len b);
	fd = nil;
}

init(nil: ref Draw->Context, args: list of string)
{
	sys = load Sys Sys->PATH;
	id := "0";
	args = tl args;
	if(args != nil)
		id = hd args;

	sys->create("/tmp", Sys->OREAD, Sys->DMDIR|8r777);
	dir := "/tmp/fleetpayload-" + id;
	if(sys->create(dir, Sys->OREAD, Sys->DMDIR|8r777) == nil)
		;	# already there
	sys->create(dir + "/calendar", Sys->OREAD, Sys->DMDIR|8r777);
	put(dir + "/id", id + "\n");
	put(dir + "/status", "ok " + id + "\n");
	put(dir + "/hello", "hello from dis " + id + "\n");
	put(dir + "/calendar/index",
		"schema=calendar\n\ndate=2026-11-13\ntitle=Fri 13\nstatus=1 event\n");
	put(dir + "/calendar/2026-11-13", "16:30  Dis payload  (inferno)\n");
	put(dir + "/calendar.status", "2 days - 1 events\n");

	if(sys->export(sys->fildes(0), dir, Sys->EXPASYNC) < 0)
		sys->fprint(stderr(), "payload: export %s: %r\n", dir);
}
