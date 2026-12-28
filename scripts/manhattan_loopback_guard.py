import sys,socket,ipaddress
def guard(event,args):
    if event in ("socket.connect","socket.bind") and args[0].family!=socket.AF_UNIX:
        if not ipaddress.ip_address(args[1][0]).is_loopback:
            raise PermissionError("only loopback TCP permitted in fixture")
    if event in ("socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr"):
        raise PermissionError("no system DNS in fixture")
sys.addaudithook(guard)
