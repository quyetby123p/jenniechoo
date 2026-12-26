// Deploy this file as the Google Apps Script Web App used by reconcile_cod_sheet_service.py.
// The Python payload uses null for cells that must remain untouched.
const WEBHOOK_SECRET = 'thay_secret_cua_anh';
const DEFAULT_PRODUCT_SHEET_NAME = 'Chi tiet SP COD';

function doPost(e) {
  const lock = LockService.getScriptLock();
  let locked = false;
  lock.waitLock(30000);
  locked = true;
  try {
    const body = JSON.parse((e.postData && e.postData.contents) || '{}');
    if (WEBHOOK_SECRET && String(body.secret || '') !== WEBHOOK_SECRET) {
      return _json({ ok: false, error: 'Unauthorized secret' });
    }

    const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
    const sheetConfig = body.sheet || {};
    const financialGid = Number(sheetConfig.gid || 0);
    const financial = spreadsheet.getSheets().find(function(sheet) {
      return sheet.getSheetId() === financialGid;
    });
    if (!financial) {
      return _json({ ok: false, error: 'Financial sheet not found for gid=' + financialGid });
    }

    const financialResult = _syncFinancialSheet(financial, Array.isArray(body.rows) ? body.rows : []);
    const productConfig = body.product_sheet || {};
    const productResult = productConfig.enabled
      ? _syncProductSheet(
          spreadsheet,
          String(productConfig.title || DEFAULT_PRODUCT_SHEET_NAME),
          Array.isArray(body.product_rows) ? body.product_rows : []
        )
      : _emptyProductResult(false);

    return _json({
      ok: Boolean(financialResult.ok && productResult.ok),
      inserted: financialResult.inserted,
      skipped_existing: financialResult.skipped_existing,
      updated_existing: financialResult.updated_existing,
      sheet_title: financial.getName(),
      product_sync: productResult,
      errors: financialResult.errors.concat(productResult.errors),
    });
  } catch (err) {
    return _json({ ok: false, error: String(err) });
  } finally {
    if (locked) lock.releaseLock();
  }
}

function _syncFinancialSheet(sheet, rows) {
  const result = { ok: true, inserted: 0, skipped_existing: 0, updated_existing: 0, errors: [] };
  const candidates = rows.filter(function(item) {
    return item && Array.isArray(item.values);
  });
  if (!candidates.length) return result;

  const existingKeys = new Map();
  const careEnabled = sheet.getRange('N3').getDisplayValue().trim().toLowerCase().replace(/\s+/g, ' ') === 'người care đơn';
  const lastRow = Math.max(3, sheet.getLastRow());
  const rowCount = Math.max(0, lastRow - 3);
  if (rowCount > 0) {
    sheet.getRange(4, 15, rowCount, 3).getDisplayValues().forEach(function(row, index) {
      const key = _financialKey(row[0], row[2]);
      if (key && !existingKeys.has(key)) existingKeys.set(key, index + 4);
    });
  }

  function fillCare(row, values) {
    const name = String(values[12] || '').trim();
    if (!careEnabled || !row || !name || name.startsWith('=') || !values[2]) return false;
    const currentPos = sheet.getRange(row, 4).getDisplayValue();
    if (currentPos && currentPos !== String(values[2])) return false;
    const cell = sheet.getRange(row, 14);
    if (!cell.isBlank()) return false;
    cell.setValue(name);
    return true;
  }

  const pending = [];
  candidates.forEach(function(item) {
    const values = _fitRow(item.values, 36);
    const key = String(item.key || '') || _financialKey(values[13], values[15]);
    if (key && existingKeys.has(key)) {
      if (fillCare(existingKeys.get(key), values)) result.updated_existing += 1;
      result.skipped_existing += 1;
      return;
    }
    pending.push(values);
    if (key) existingKeys.set(key, 0);
  });
  if (!pending.length) return result;

  const startRow = _firstAppendRow(sheet, 17, 4);
  const endRow = startRow + pending.length - 1;
  const current = sheet.getRange(startRow, 2, pending.length, 36).getValues();
  const merged = current.map(function(existing, rowIndex) {
    const incoming = pending[rowIndex];
    return existing.map(function(oldValue, columnIndex) {
      // B:AK payload index 10 is column L, a formula-managed column.
      if (columnIndex === 10) return oldValue;
      const newValue = incoming[columnIndex];
      return newValue === null || typeof newValue === 'undefined' ? oldValue : newValue;
    });
  });
  sheet.getRange(startRow, 2, pending.length, 10).setValues(merged.map(function(row) { return row.slice(0, 10); }));
  // L:M are managed by the sheet. Never replace an existing N value or formula.
  sheet.getRange(startRow, 15, pending.length, 23).setValues(merged.map(function(row) { return row.slice(13, 36); }));
  pending.forEach(function(values, index) { fillCare(startRow + index, values); });
  result.inserted = pending.length;
  return result;
}

function _syncProductSheet(spreadsheet, title, rows) {
  const result = _emptyProductResult(true);
  result.attempted = rows.filter(function(item) {
    return item && Array.isArray(item.values);
  }).length;
  const name = String(title || DEFAULT_PRODUCT_SHEET_NAME).trim() || DEFAULT_PRODUCT_SHEET_NAME;
  let sheet = spreadsheet.getSheetByName(name);
  if (!sheet) {
    sheet = spreadsheet.insertSheet(name);
    result.created = true;
  }
  result.sheet_title = name;
  _ensureProductHeader(sheet);
  _ensureProductReturnStatusRule(sheet);

  const existing = new Map();
  const lastRow = Math.max(1, sheet.getLastRow());
  if (lastRow >= 2) {
    let contextLabel = '';
    let contextPos = '';
    let contextSettlement = '';
    sheet.getRange(2, 1, lastRow - 1, 9).getDisplayValues().forEach(function(row, offset) {
      const sku = String(row[2] || '').trim();
      if (!sku) {
        contextLabel = '';
        contextPos = '';
        contextSettlement = '';
        return;
      }
      const label = String(row[0] || '').trim() || contextLabel;
      const pos = String(row[1] || '').trim() || contextPos;
      const settlement = String(row[7] || '').trim() || contextSettlement;
      const key = _productKey([label, pos, row[2], row[3], row[4], row[5], row[6], settlement, row[8]]);
      if (key && !existing.has(key)) existing.set(key, { row: offset + 2, values: row });
      contextLabel = label;
      contextPos = pos;
      contextSettlement = settlement;
    });
  }

  const pending = [];
  const repairs = [];
  rows.forEach(function(item) {
    if (!item || !Array.isArray(item.values)) return;
    const values = _fitRow(item.values, 9);
    const key = String(item.key || '') || _productKey(values);
    if (!key) return;
    const old = existing.get(key);
    if (old) {
      result.skipped_existing += 1;
      [[0, 'A'], [1, 'B'], [2, 'C'], [3, 'D'], [4, 'E'], [5, 'F'], [7, 'H'], [8, 'I']].forEach(function(pair) {
        const index = pair[0];
        const column = pair[1];
        const expected = values[index] === null || typeof values[index] === 'undefined' ? '' : values[index];
        if (!String(expected).trim()) {
          if (['A', 'B', 'H'].indexOf(column) >= 0 && String(old.values[index] || '').trim()) {
            repairs.push({ row: old.row, column: column, value: '' });
          }
          return;
        }
        if (String(expected) !== String(old.values[index] || '')) {
          repairs.push({ row: old.row, column: column, value: expected });
        }
      });
      return;
    }
    pending.push(values);
    existing.set(key, { row: 0, values: values });
  });

  if (pending.length) {
    const startRow = _firstBlankRow(sheet, 3, 2);
    const current = sheet.getRange(startRow, 1, pending.length, 9).getValues();
    const merged = current.map(function(existingRow, rowIndex) {
      const incoming = pending[rowIndex];
      const row = existingRow.slice();
      [0, 1, 2, 3, 4, 5, 7, 8].forEach(function(index) {
        if (incoming[index] !== null && typeof incoming[index] !== 'undefined') row[index] = incoming[index];
      });
      return row;
    });
    sheet.getRange(startRow, 1, pending.length, 6).setValues(merged.map(function(row) { return row.slice(0, 6); }));
    sheet.getRange(startRow, 8, pending.length, 2).setValues(merged.map(function(row) { return row.slice(7, 9); }));
    result.inserted = pending.length;
  }
  repairs.forEach(function(update) {
    sheet.getRange(update.column + update.row).setValue(update.value);
  });
  result.updated_existing = new Set(repairs.map(function(item) { return item.row; })).size;
  _mergeAndCenterProductGroups(sheet);
  return result;
}

function _ensureProductHeader(sheet) {
  const expected = [['Nhãn', 'Mã đơn POS', 'Mã sản phẩm', 'Màu', 'Size', 'Số lượng', 'Giá vốn', 'Ngày đối soát', 'Trạng thái']];
  const current = sheet.getRange(1, 1, 1, 9).getDisplayValues();
  if (current[0].every(function(value) { return !String(value || '').trim(); })) {
    sheet.getRange(1, 1, 1, 9).setValues(expected);
    return;
  }
  if (JSON.stringify(current) !== JSON.stringify(expected)) throw new Error('Product sheet header mismatch');
}

function _emptyProductResult(enabled) {
  return {
    enabled: enabled,
    ok: true,
    sheet_title: DEFAULT_PRODUCT_SHEET_NAME,
    created: false,
    attempted: 0,
    inserted: 0,
    skipped_existing: 0,
    updated_existing: 0,
    errors: [],
  };
}

function _firstBlankRow(sheet, column, startRow) {
  const lastRow = Math.max(startRow, sheet.getLastRow());
  const values = sheet.getRange(startRow, column, Math.max(1, lastRow - startRow + 1), 1).getDisplayValues();
  for (let index = 0; index < values.length; index += 1) {
    if (!String(values[index][0] || '').trim()) return startRow + index;
  }
  return lastRow + 1;
}

function _firstAppendRow(sheet, column, startRow) {
  const lastRow = Math.max(startRow, sheet.getLastRow());
  const values = sheet.getRange(startRow, column, Math.max(1, lastRow - startRow + 1), 1).getDisplayValues();
  let lastOccupiedRow = startRow - 1;
  values.forEach(function(row, index) {
    if (String(row[0] || '').trim()) lastOccupiedRow = startRow + index;
  });
  return lastOccupiedRow + 1;
}

function _fitRow(values, length) {
  const result = Array.isArray(values) ? values.slice(0, length) : [];
  while (result.length < length) result.push(null);
  return result;
}

function _financialKey(awb, settlementDate) {
  const normalizedAwb = String(awb || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  const normalizedDate = _toYmd(settlementDate);
  return normalizedAwb && normalizedDate ? normalizedAwb + '|' + normalizedDate : '';
}

function _productKey(row) {
  if (!Array.isArray(row)) return '';
  const parts = [0, 1, 2, 3, 4, 7].map(function(index) {
    return _normalizeKey(row[index]);
  });
  if (!parts[1] || !parts[2]) return '';
  return parts.join('|');
}

function _mergeAndCenterProductGroups(sheet) {
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return;
  // Google Sheets rejects merge() while a basic filter covers the rows.
  // Merging is visual-only, so keep the data sync successful and let the
  // next manual formatting pass merge cells after the filter is removed.
  try {
    if (sheet.getFilter()) return;
  } catch (err) {
    Logger.log('Could not inspect product-sheet filter: ' + err);
  }
  const values = sheet.getRange(2, 1, lastRow - 1, 9).getDisplayValues();
  const groups = [];
  let currentIdentity = '';
  let currentStart = 0;
  let currentEnd = 0;
  let contextLabel = '';
  let contextPos = '';
  let contextSettlement = '';

  function pushCurrent() {
    if (currentStart && currentEnd - currentStart + 1 > 1) {
      groups.push([currentStart, currentEnd]);
    }
  }

  values.forEach(function(row, offset) {
    const rowNumber = offset + 2;
    const sku = String(row[2] || '').trim();
    if (!sku) {
      pushCurrent();
      currentIdentity = '';
      currentStart = 0;
      currentEnd = 0;
      contextLabel = '';
      contextPos = '';
      contextSettlement = '';
      return;
    }

    const label = String(row[0] || '').trim() || contextLabel;
    const pos = String(row[1] || '').trim() || contextPos;
    const settlement = String(row[7] || '').trim() || contextSettlement;
    if (!pos) {
      pushCurrent();
      currentIdentity = '';
      currentStart = 0;
      currentEnd = 0;
      return;
    }
    const identity = [_normalizeKey(label), _normalizeKey(pos), _normalizeKey(settlement)].join('|');
    if (identity !== currentIdentity) {
      pushCurrent();
      currentIdentity = identity;
      currentStart = rowNumber;
    }
    currentEnd = rowNumber;
    contextLabel = label;
    contextPos = pos;
    contextSettlement = settlement;
  });
  pushCurrent();

  groups.forEach(function(group) {
    const startRow = group[0];
    const rowCount = group[1] - group[0] + 1;
    [1, 2, 8].forEach(function(column) {
      try {
        const range = sheet.getRange(startRow, column, rowCount, 1);
        range.breakApart();
        range.merge();
        range.setHorizontalAlignment('left');
        range.setVerticalAlignment('middle');
      } catch (err) {
        Logger.log('Skipping product-group merge: ' + err);
      }
    });
  });
}

function _ensureProductReturnStatusRule(sheet) {
  const range = sheet.getRange('I2:I');
  const rules = sheet.getConditionalFormatRules();
  const exists = rules.some(function(rule) {
    const condition = rule.getBooleanCondition();
    if (!condition || condition.getCriteriaType() !== SpreadsheetApp.BooleanCriteria.TEXT_CONTAINS_TEXT) return false;
    const values = condition.getCriteriaValues() || [];
    if (!values.some(function(value) { return String(value || '').trim().toLowerCase() === 'hoàn'; })) return false;
    return rule.getRanges().some(function(item) {
      return item.getColumn() === 9 && item.getNumColumns() === 1 && item.getRow() === 2;
    });
  });
  if (exists) return;
  rules.push(
    SpreadsheetApp.newConditionalFormatRule()
      .whenTextContains('Hoàn')
      .setBackground('#FCE4D6')
      .setRanges([range])
      .build()
  );
  sheet.setConditionalFormatRules(rules);
}

function _normalizeKey(value) {
  return String(value || '').toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]/g, '');
}

function _toYmd(value) {
  if (!value) return '';
  const text = String(value).trim();
  const match = text.match(/^(\d{4})[-\/]?(\d{2})[-\/]?(\d{2})/);
  if (match) return match[1] + '-' + match[2] + '-' + match[3];
  const slash = text.match(/^(\d{2})[\/-](\d{2})[\/-](\d{4})/);
  if (slash) return slash[3] + '-' + slash[2] + '-' + slash[1];
  const parsed = new Date(value);
  if (isNaN(parsed.getTime())) return '';
  return Utilities.formatDate(parsed, Session.getScriptTimeZone(), 'yyyy-MM-dd');
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

