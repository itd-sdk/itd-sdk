"""
iii     iii ttttttttttt    dddddddd
iii   iiiii     ttt       ddd   ddd
iii iii iii     ttt       ddd   ddd
iiiii   iii     ttt    ddddddddddddddd
iiii    iii     ttt    dd           dd

    ssssssss  dddddddddd     kkk   kkk
   sss        ddd     ddd    kkk   kkk
   sss        ddd      ddd   kkk   kkk
     sssssss  ddd      ddd   kkk  kkk
         sss  ddd      ddd   kkkkkk
         sss  ddd     ddd    kkk  kkk
    ssssss    dddddddddd     kkk   kkk

                           by firezdev
                             ИТД: @fdg
"""

from uuid import UUID

from pydantist.format import register

from itd.app import App
from itd.client import Client

register(str, UUID, lambda x: UUID(x))

__all__ = ['Client', 'App']
