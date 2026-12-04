-- Stored rows from the synthetic trials.xlsx fixture imported by 5420cb9.
-- The four repeated-value cells and the short sheet's full preview keep the old schema small.
CREATE TABLE materials (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
            version TEXT NOT NULL, UNIQUE(project_id, name)
        );
INSERT INTO materials VALUES ('91720d394b5f47d5af0680a0e7f9645d','01116816f27249878a7d4f8c2c7c7000','trials.xlsx','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17');
CREATE TABLE material_versions (
            material_id TEXT NOT NULL REFERENCES materials(id), version TEXT NOT NULL,
            pages INTEGER NOT NULL, format TEXT NOT NULL DEFAULT 'pdf', PRIMARY KEY(material_id, version)
        );
INSERT INTO material_versions VALUES ('91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',2,'xlsx');
CREATE TABLE material_layouts (
            material_id TEXT NOT NULL, version TEXT NOT NULL, parser_version TEXT NOT NULL,
            issues TEXT NOT NULL, units INTEGER,
            PRIMARY KEY(material_id, version, parser_version),
            FOREIGN KEY(material_id, version) REFERENCES material_versions(material_id, version)
        );
INSERT INTO material_layouts VALUES ('91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17','xlsx-2','[]',2);
CREATE TABLE material_passages (
            passage_rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            material_id TEXT NOT NULL, version TEXT NOT NULL, page INTEGER NOT NULL,
            text TEXT NOT NULL,
            FOREIGN KEY(material_id, version) REFERENCES material_versions(material_id, version)
        );
INSERT INTO material_passages VALUES (1,'9eaeb4b46e594422adb30dc8d4a53361','91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',1,'实验	2024 温度（℃）
火山组乙	24');
INSERT INTO material_passages VALUES (2,'9d1e8272067d44b68947300df17d81fe','91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',1,'实验	2025 温度（℃）
火山组乙	24');
INSERT INTO material_passages VALUES (203,'6b30a412c640488498c11b4a39335761','91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',2,'实验	2024 温度（℃）	2025 温度（℃）
另一次观测	24	24');
INSERT INTO material_passages VALUES (204,'1307bf4a94dd4e97904ea08ebd2e0eaa','91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',2,'实验	2024 温度（℃）
另一次观测	24');
INSERT INTO material_passages VALUES (205,'817d8613bdbd4fd28e2f06f9055a86a4','91720d394b5f47d5af0680a0e7f9645d','1f253217cdfde5a8d8a230de3e4440a749fec7a56ce91df310da7e8a2c617c17',2,'实验	2025 温度（℃）
另一次观测	24');
CREATE TABLE material_passage_locations (
            passage_rowid INTEGER PRIMARY KEY REFERENCES material_passages(passage_rowid),
            parser_version TEXT NOT NULL, box TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'text',
            locator TEXT
        );
INSERT INTO material_passage_locations VALUES (1,'xlsx-2','null','table','{"kind": "sheet", "unit": 1, "sheet": "\u91c7\u6837\u7ed3\u679c", "range": "B2", "label": "\u5de5\u4f5c\u8868\u300c\u91c7\u6837\u7ed3\u679c\u300d B2", "columns": ["A", "B"], "records": [1, 2]}');
INSERT INTO material_passage_locations VALUES (2,'xlsx-2','null','table','{"kind": "sheet", "unit": 1, "sheet": "\u91c7\u6837\u7ed3\u679c", "range": "C2", "label": "\u5de5\u4f5c\u8868\u300c\u91c7\u6837\u7ed3\u679c\u300d C2", "columns": ["A", "C"], "records": [1, 2]}');
INSERT INTO material_passage_locations VALUES (203,'xlsx-2','null','table','{"kind": "sheet", "unit": 2, "sheet": "\u590d\u6838\u8bb0\u5f55", "range": "A1:C2", "label": "\u5de5\u4f5c\u8868\u300c\u590d\u6838\u8bb0\u5f55\u300d A1:C2", "columns": ["A", "B", "C"], "records": [1, 2], "preview_only": true}');
INSERT INTO material_passage_locations VALUES (204,'xlsx-2','null','table','{"kind": "sheet", "unit": 2, "sheet": "\u590d\u6838\u8bb0\u5f55", "range": "B2", "label": "\u5de5\u4f5c\u8868\u300c\u590d\u6838\u8bb0\u5f55\u300d B2", "columns": ["A", "B"], "records": [1, 2]}');
INSERT INTO material_passage_locations VALUES (205,'xlsx-2','null','table','{"kind": "sheet", "unit": 2, "sheet": "\u590d\u6838\u8bb0\u5f55", "range": "C2", "label": "\u5de5\u4f5c\u8868\u300c\u590d\u6838\u8bb0\u5f55\u300d C2", "columns": ["A", "C"], "records": [1, 2]}');
CREATE VIRTUAL TABLE material_fts USING fts5(words);
INSERT INTO material_fts(rowid,words) VALUES (1,'实验 2024 温度 火山 组乙 24 工作 表 采样 结果 b2');
INSERT INTO material_fts(rowid,words) VALUES (2,'实验 2025 温度 火山 组乙 24 工作 表 采样 结果 c2');
INSERT INTO material_fts(rowid,words) VALUES (203,'');
INSERT INTO material_fts(rowid,words) VALUES (204,'实验 2024 温度 另 一次 观测 24 工作 表 复核 记录 b2');
INSERT INTO material_fts(rowid,words) VALUES (205,'实验 2025 温度 另 一次 观测 24 工作 表 复核 记录 c2');
INSERT INTO projects (id,title,goal) VALUES ('01116816f27249878a7d4f8c2c7c7000','多格式旧库验收','在采样结果找到火山组乙 2025 温度及单位。');
