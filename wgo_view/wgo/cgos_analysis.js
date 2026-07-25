export function parseCgosAnalysis(value) {
	try {
		return JSON.parse(value);
	} catch (error) {
		console.warn("Invalid CGOS analysis", error);
		return null;
	}
}
