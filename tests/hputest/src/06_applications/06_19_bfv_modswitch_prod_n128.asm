dload x10, x11, p0, 1, 0, 32
pmodld 0
dload x10, x11, p1, 0, 0, 1
dload x10, x11, p3, 0, 0, 0
padd p1, p1, p3
pmodld 1
dload x10, x11, p4, 0, 0, 0
dload x10, x11, p5, 0, 0, 0
padd p4, p4, p5
pmodld 2
dload x10, x11, p6, 0, 0, 0
dload x10, x11, p7, 0, 0, 0
padd p6, p6, p7
pmodld 3
dload x10, x11, p8, 0, 0, 0
dload x10, x11, p9, 0, 0, 0
padd p8, p8, p9
pmodld 0
pmul p10, p8, 1
psub p1, p1, p10
pfree p10
dload x10, x11, p2, 0, 1, 32
pmul p1, p1, p2, 1
pmodld 1
pmul p10, p8, 1
psub p4, p4, p10
pfree p10
dload x10, x11, p2, 0, 1, 32
pmul p4, p4, p2, 1
pmodld 2
pmul p8, p8, 1
psub p6, p6, p8
pfree p8
dload x10, x11, p2, 0, 1, 32
pmul p6, p6, p2, 1
pmodld 0
dload x10, x11, p8, 0, 0, 0
padd p8, p8, p3
pmodld 1
dload x10, x11, p10, 0, 0, 0
padd p10, p10, p5
pmodld 2
dload x10, x11, p11, 0, 0, 0
padd p11, p11, p7
pmodld 3
dload x10, x11, p12, 0, 0, 0
padd p12, p12, p9
pmodld 0
pmul p13, p12, 1
psub p8, p8, p13
pfree p13
dload x10, x11, p2, 0, 1, 32
pmul p8, p8, p2, 1
pmodld 1
pmul p13, p12, 1
psub p10, p10, p13
pfree p13
dload x10, x11, p2, 0, 1, 32
pmul p10, p10, p2, 1
pmodld 2
pmul p12, p12, 1
psub p11, p11, p12
pfree p12
dload x10, x11, p2, 0, 1, 32
pmul p11, p11, p2, 1
pmodld 0
dload x10, x11, p12, 0, 0, 0
padd p12, p12, p3
pfree p3
pmodld 1
dload x10, x11, p3, 0, 0, 0
padd p3, p3, p5
pfree p5
pmodld 2
dload x10, x11, p5, 0, 0, 0
padd p5, p5, p7
pfree p7
pmodld 3
dload x10, x11, p7, 0, 0, 0
padd p7, p7, p9
pfree p9
pmodld 0
pmul p9, p7, 1
psub p12, p12, p9
pfree p9
dload x10, x11, p2, 0, 1, 32
pmul p12, p12, p2, 1
pmodld 1
pmul p9, p7, 1
psub p3, p3, p9
pfree p9
dload x10, x11, p2, 0, 1, 32
pmul p3, p3, p2, 1
pmodld 2
pmul p7, p7, 1
psub p5, p5, p7
pfree p7
dload x10, x11, p2, 0, 1, 32
pmul p5, p5, p2, 1
dstore x10, x11, p1, 1, 0
dstore x10, x11, p4, 1, 0
dstore x10, x11, p6, 1, 0
dstore x10, x11, p8, 1, 0
dstore x10, x11, p10, 1, 0
dstore x10, x11, p11, 1, 0
dstore x10, x11, p12, 1, 0
dstore x10, x11, p3, 1, 0
dstore x10, x11, p5, 1, 0
pfree p2
pfree p0
psync
