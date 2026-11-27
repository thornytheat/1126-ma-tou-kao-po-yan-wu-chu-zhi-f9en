from math import ceil
from collections import defaultdict
from .contracts import AssignmentRequest
from .planner import book

def request_for(ship, slots, high, probability, urgent, manual):
    """用单一报港版本的上界与概率构造派工申请，避免跨版本拼装。"""
    return AssignmentRequest(ship.call, ship.eta, ceil(high), ship.perishable,
                             urgent, manual, slots[ship.call],
                             1 if ship.boxes<200 else 2,
                             90 if ship.perishable>25 else 150)

def requests(ships, estimate, risk, windows):
    output=[]
    for ship in ships:
        stay=estimate[ship.call]
        probability=risk[ship.call]
        output.append(request_for(ship, windows, stay.high, probability["risk"],
                                  probability["urgent"],
                                  stay.manual or not probability["in_domain"]))
    return tuple(output)

def committed_blocks(bookings):
    blocks=defaultdict(list)
    for order in bookings:
        if order.berth and order.moor is not None and order.sail is not None:
            blocks[order.berth].append((order.moor,order.sail,order.call))
    return {key:tuple(sorted(lines)) for key,lines in sorted(blocks.items())}
