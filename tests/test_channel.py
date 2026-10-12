import asyncio

from aceclient.channel import Output

PACKET = b"\x47" + bytes(187)


def test_late_viewer_gets_the_recent_backlog():
    out = Output()
    for i in range(5):
        out(PACKET * 3 + bytes([i]))  # not a packet multiple: tells pieces apart

    async def first_two():
        got = []

        async def send(data):
            got.append(data)
            if len(got) == 2:
                raise asyncio.CancelledError

        try:
            await out.consume(send)
        except asyncio.CancelledError:
            pass
        return got

    got = asyncio.run(first_two())
    assert got[0].startswith(PACKET)  # starts on a packet boundary
    assert got[1] == PACKET * 3 + bytes([1])  # then the pieces that followed
