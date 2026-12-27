class_name Ops
extends RefCounted


static func both(a: bool, b: bool) -> bool:
	return a && b


static func either(a: bool, b: bool) -> bool:
	return a || b


static func opposite(a: bool) -> bool:
	return !a


static func tight(a: bool, b: bool) -> bool:
	return a&&!b


static func glued(a: bool) -> bool:
	return!a


static func nested(a: bool, b: bool, c: bool) -> bool:
	return !(a && b) || c


static func mixed(a: bool, b: bool, c: bool) -> bool:
	return a and !b || not c


static func twice(a: bool) -> bool:
	return !!a


static func spaced(a: bool) -> bool:
	return ! a


static func words_then_mark(a: bool) -> bool:
	return not !a


static func branch(a: bool, b: bool) -> int:
	if!a:
		return 1
	elif !b && a:
		return 2
	return 3


static func pick(a: bool) -> int:
	return 10 if !a else 20


static func absent(needle: int, hay: Array) -> bool:
	return !needle in hay


static func differs(a: int, b: int) -> bool:
	return !a == b


static func filled(text: String) -> bool:
	return !text.is_empty()


static func loops(limit: int) -> int:
	var done := false
	var turns := 0
	while !done && turns < 9:
		turns += 1
		done = turns >= limit
	return turns


static func by_lambda(values: Array) -> int:
	var keep := func(v: int) -> bool: return !(v < 0) && v != 3
	return values.filter(keep).size()


static func listed(a: bool, b: bool) -> Array:
	return [!a, a||b]


static func broken_line(a: bool, b: bool) -> bool:
	return (
		a
		|| !b
	)


static func matched(a: bool, v: int) -> int:
	match v:
		1 when !a:
			return 11
		_:
			return 12


static func defaulted(flag := !false) -> bool:
	return flag


static func untested(a: bool, b: bool) -> bool:
	return !a && b || a
