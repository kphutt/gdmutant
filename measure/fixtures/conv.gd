class_name Conv
extends RefCounted


static func no_items(items: Array) -> bool:
	return !items


static func no_count(count: int) -> bool:
	return !count


static func no_label(label: String) -> bool:
	return !label


static func no_object(thing: Object) -> bool:
	return !thing


static func stored(items: Array) -> int:
	var none: bool = !items
	return 1 if none else 2


static func inferred(items: Array) -> int:
	var none := !items
	return 1 if none else 2


static func guarded(items: Array) -> int:
	if !items:
		return 1
	return 2


static func loose(items) -> int:
	var none: bool = !items
	return 1 if none else 2
