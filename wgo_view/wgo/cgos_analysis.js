export function parseCgosAnalysis(value) {
	try {
		const parsed = JSON.parse(value);
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
		if (parsed.moves != null) {
			if (!Array.isArray(parsed.moves)) return null;
			for (const info of parsed.moves) {
				if (!info || typeof info !== "object" || Array.isArray(info)) return null;
				if (info.move != null && typeof info.move !== "string") return null;
				if (info.pv != null && typeof info.pv !== "string") return null;
			}
		}
		return parsed;
	} catch (error) {
		console.warn("Invalid CGOS analysis", error);
		return null;
	}
}
