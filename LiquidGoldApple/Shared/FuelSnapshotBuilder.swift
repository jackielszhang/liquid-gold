import Foundation

/// Flattens the published JSON + the user's selection into UI-ready values.
///
/// The pipeline already computed next-price and recommendation copy. This
/// builder only picks the matching region/fuel, estimates tank impact, and
/// marks data older than 48 hours as stale.
public enum FuelSnapshotBuilder {
    private static let staleWindow: TimeInterval = 48 * 60 * 60

    public static func build(
        loadedPayload: LoadedFuelPayload,
        selection: FuelSelection,
        now: Date = .now
    ) -> FuelSnapshot? {
        guard
            let priceSet = loadedPayload.payload.prices[selection.fuelType.payloadKey],
            let recommendation = loadedPayload.payload.recommendation[selection.fuelType.payloadKey]
        else {
            return nil
        }

        let currentPrice = priceSet.currentPrice(for: selection.region)
        let updatedDate = isoDateTime(loadedPayload.payload.lastUpdated)
        let today = calendar.startOfDay(for: now)
        let effectiveDate = isoDate(priceSet.effectiveDate)
        let adjustmentDate = isoDate(loadedPayload.payload.nextAdjustmentDate)
        let priceIsCurrent = effectiveDate == currentAdjustmentDate(today)
        let updateIsRecent = updatedDate.map { (0...staleWindow).contains(now.timeIntervalSince($0)) } ?? false
        let forecastIsRecent = isoDate(loadedPayload.payload.forecast.asOfDate).map {
            let age = calendar.dateComponents([.day], from: $0, to: today).day ?? -1
            return (0..<3).contains(age) && $0 >= (effectiveDate ?? .distantFuture)
        } ?? false
        let adjustmentIsFuture = adjustmentDate.map { $0 > today } ?? false
        let sourcesAreOK = loadedPayload.payload.sourceStatus.officialPrices == "ok"
            && loadedPayload.payload.sourceStatus.forecast == "ok"
        let adviceIsValid = priceIsCurrent && updateIsRecent && forecastIsRecent && adjustmentIsFuture && sourcesAreOK
        let isStale = !priceIsCurrent || !updateIsRecent
        let isFallback = loadedPayload.source != .remote
        let change = adviceIsValid ? recommendation.changeCentsPerLitre : nil

        // Cents * litres / 100 = rands on the next fill if the forecast holds.
        let estimatedTankImpact = change.map { ($0 * selection.tankSizeLitres) / 100 }

        var statusParts: [String] = []
        if isFallback {
            statusParts.append(loadedPayload.source == .cache ? "Offline cache" : "Bundled sample")
        }
        if isStale {
            statusParts.append("Stale")
        }
        if statusParts.isEmpty {
            statusParts.append("Live data")
        }
        if !adviceIsValid {
            statusParts.append("Forecast unavailable")
        }

        return FuelSnapshot(
            selection: selection,
            currentPrice: currentPrice,
            priceEffectiveDate: effectiveDate,
            nextPrice: adviceIsValid ? recommendation.nextPriceCentsPerLitre?.price(for: selection.region) : nil,
            change: change,
            estimatedTankImpact: estimatedTankImpact,
            nextAdjustmentDate: adjustmentIsFuture ? adjustmentDate : nil,
            bestFillUpDate: adviceIsValid ? isoDate(recommendation.bestFillUpDate) : nil,
            recommendationAction: adviceIsValid ? recommendation.action : "unknown",
            recommendationText: adviceIsValid ? recommendation.headline : "Forecast unavailable",
            recommendationBody: adviceIsValid ? recommendation.body : "Showing the last verified price. Fresh data is needed before recommending when to fill.",
            confidenceText: confidenceText(
                forecast: loadedPayload.payload.forecast,
                isStale: !adviceIsValid
            ),
            statusText: statusParts.joined(separator: " • "),
            isStale: isStale,
            isFallback: isFallback
        )
    }

    private static var calendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Africa/Johannesburg")!
        return calendar
    }

    private static func currentAdjustmentDate(_ today: Date) -> Date? {
        guard let month = calendar.dateInterval(of: .month, for: today)?.start else { return nil }
        let offset = (4 - calendar.component(.weekday, from: month) + 7) % 7
        guard let adjustment = calendar.date(byAdding: .day, value: offset, to: month) else { return nil }
        if today >= adjustment { return adjustment }
        guard let prior = calendar.date(byAdding: .day, value: -1, to: month) else { return nil }
        return currentAdjustmentDate(prior)
    }

    private static func confidenceText(forecast: ForecastPayload, isStale: Bool) -> String {
        if isStale { return "Forecast stale" }
        switch forecast.confidence {
        case "high": return "Forecast confidence: high"
        case "medium": return "Forecast confidence: medium"
        case "low": return "Forecast confidence: low"
        default: return "Forecast confidence: unknown"
        }
    }

    private static func isoDate(_ value: String?) -> Date? {
        guard let value else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withFullDate]
        formatter.timeZone = calendar.timeZone
        return formatter.date(from: value)
    }

    private static func isoDateTime(_ value: String) -> Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: value)
    }
}
